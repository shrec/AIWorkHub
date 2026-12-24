from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import hashlib
import importlib.abc
import importlib.machinery
import importlib.util
import inspect
import json
import os
import sys
import threading
import time
import types
import typing
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Literal


# NF-2026-01988: ``import aiworkhub.server`` used to execute 197 aiworkhub modules
# (8-13 s idle, 51.6 s under xdist load, past the client's 30 s connect timeout),
# although registering the tools needs only names, docstrings and signatures.
# While this module body runs, an aiworkhub submodule bound by ``from . import
# name`` -- here or in a module imported from here -- is created through
# importlib's LazyLoader: the one canonical module object is in sys.modules and
# on the package at once, and its code runs on the first attribute access. So
# ``server.task_store`` is ``aiworkhub.task_store`` and
# ``monkeypatch.setattr(server.task_store, ...)`` patches the real module.
# ``from .x import name`` still executes ``x`` immediately. The finder serves
# only the thread importing this module, goes inert when that import fails, and
# is removed before the module body ends; it never changes which tools register.
_DEFERRED_IMPORT_PREFIX = f"{__package__}."
_DEFERRED_IMPORT_LOADERS = (
    importlib.machinery.SourceFileLoader,
    importlib.machinery.SourcelessFileLoader,
)
# Tool bodies run on worker threads, so two calls may each be first to touch a
# deferred module, and other threads import normally meanwhile. Each deferred
# module therefore takes CPython's own import lock type: its deadlock detector
# then sees every wait, deferred or not. One shared RLock did not -- a thread
# importing X and reading a deferred module waited forever on a thread executing
# a deferred module that imports X, and every later tool call hung (NF-2026-02909).
_import_bootstrap: Any = importlib._bootstrap  # type: ignore[attr-defined]


class _DeferredModule(importlib.util._LazyModule):
    """A deferred module that still loads after sys.modules replaced it.

    CPython's ``_LazyModule`` raises ``ValueError`` ("substituted in
    sys.modules during a lazy load") when, by the first attribute access,
    ``sys.modules[name]`` is no longer this object.  An eagerly imported module
    that a later plain import, ``importlib.reload`` or a test's
    pop/reimport/setitem replaced keeps working, so a deferred one must too: the
    stale object executes its own code into itself and never touches the
    replacement (NF-2026-02728).  Unlike an eager import, module code that reads
    ``sys.modules[__name__]`` while it runs sees the replacement; no deferred
    aiworkhub module does.  A failed execution restores the namespace it found,
    so a retry starts clean.  Every first execution takes the module's own lock.
    """

    def __getattribute__(self, attr: str) -> Any:
        spec = object.__getattribute__(self, "__spec__")
        state = spec.loader_state
        lock = state["lock"]
        try:
            lock.acquire()
        except _import_bootstrap._DeadlockError:
            # The thread executing this module waits for a module this thread is
            # importing. Waiting back can never end, so read the partly
            # initialised module, as a single-threaded circular import does.
            return state["__class__"].__getattribute__(self, attr)
        try:
            if object.__getattribute__(self, "__class__") is _DeferredModule:
                module_class = state["__class__"]
                if state["is_loading"]:
                    # Re-entrant access while this module's own code runs.
                    return module_class.__getattribute__(self, attr)
                state["is_loading"] = True
                namespace = module_class.__getattribute__(self, "__dict__")
                before = state["__dict__"]
                # Attributes assigned before the load win, as in an eager import.
                assigned = {
                    key: value for key, value in namespace.items()
                    if key not in before or before[key] is not value
                }
                try:
                    spec.loader.exec_module(self)
                except BaseException:
                    state["is_loading"] = False
                    # Drop the failed run's partial globals: a retry would count
                    # them as caller assignments and keep them over its own.
                    namespace.clear()
                    namespace.update(before)
                    namespace.update(assigned)
                    raise
                namespace.update(assigned)
                if object.__getattribute__(self, "__class__") is _DeferredModule:
                    object.__setattr__(self, "__class__", module_class)
        finally:
            lock.release()
        return getattr(self, attr)


class _SerializedLazyLoader(importlib.util.LazyLoader):
    """LazyLoader whose deferred modules execute under a ``_ModuleLock`` of their own."""

    def exec_module(self, module: types.ModuleType) -> None:
        super().exec_module(module)
        # Plain attribute access on the lazy module would execute it now.
        spec = object.__getattribute__(module, "__spec__")
        state = spec.loader_state
        if isinstance(state, dict):
            state["lock"] = _import_bootstrap._ModuleLock(spec.name)
            state.setdefault("is_loading", False)
        object.__setattr__(module, "__class__", _DeferredModule)


class _DeferredImplementationFinder(importlib.abc.MetaPathFinder):
    """Create aiworkhub submodules imported while server.py loads as lazy modules."""

    def __init__(self, module: types.ModuleType) -> None:
        self._module = module
        self._thread_id = threading.get_ident()

    def active(self) -> bool:
        return (
            threading.get_ident() == self._thread_id
            and sys.modules.get(self._module.__name__) is self._module
        )

    def find_spec(self, fullname: str, path: Any, target: Any = None) -> Any:
        if not fullname.startswith(_DEFERRED_IMPORT_PREFIX) or not self.active():
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec is None or not isinstance(spec.loader, _DEFERRED_IMPORT_LOADERS):
            return None
        spec.loader = _SerializedLazyLoader(spec.loader)
        return spec


_deferred_import_finder = _DeferredImplementationFinder(sys.modules[__name__])
sys.meta_path.insert(0, _deferred_import_finder)

from . import (
    needfix_store,
    roadmap_store,
    sdlc_outcome_metrics,
    skill_registry_store,
    task_store,
    tool_recipes_store,
    validation_auto_rework,
)
from . import mcp_call_meter as _call_meter
from . import mcp_tool_metadata as _tool_metadata
from .tool_recovery import (
    missing_required_refusal,
    resolve_tool_arguments,
    unknown_tool_message,
)

MCP_SURFACE_ENV = "AIWORKHUB_MCP_SURFACE"
MCP_SURFACE_ALL = _tool_metadata.MCP_PROFILE_ALL
MCP_SURFACE_MANAGER = _tool_metadata.MCP_PROFILE_MANAGER
MCP_SURFACES = _tool_metadata.MCP_SURFACES
MCP_DASHBOARD_TOOL_PREFIX = _tool_metadata.MCP_DASHBOARD_TOOL_PREFIX

# The dashboard runs in its own process, so the manager profile keeps no dashboard tool:
# NeedFix triage/accept is needfix_transition, the queue summary aiworkhub_task_plan_snapshot.
# Both names stay exported (empty) for importers. MCP_TOOL_PROFILES is authoritative; a test
# pins this set to its manager dashboard entries.
MANAGER_SURFACE_DASHBOARD_KEEP_REASONS: dict[str, str] = {}
MANAGER_SURFACE_DASHBOARD_KEEP = frozenset(MANAGER_SURFACE_DASHBOARD_KEEP_REASONS)

_UNKNOWN_SURFACE_LOCK = threading.Lock()
# Bounds the reported-value set; later distinct bad values fall back silently.
_UNKNOWN_SURFACE_REPORT_LIMIT = 16
_unknown_surfaces_reported: set[str] = set()


def mcp_surface() -> str:
    """Return the active MCP profile named by AIWORKHUB_MCP_SURFACE (case/space-insensitive).

    Unset or blank is "manager" (RM-2026-00078): a client config that names no
    surface gets the LLM-facing profile, not the webview-only dashboard tools.
    manager, worker, dashboard and all name themselves. Any other value also falls
    back to "manager", saying so in one stderr line per distinct value (first
    _UNKNOWN_SURFACE_REPORT_LIMIT values) -- never stdout, the stdio protocol channel.
    """
    value = os.environ.get(MCP_SURFACE_ENV, "").strip().lower()
    if not value:
        return MCP_SURFACE_MANAGER
    if value in MCP_SURFACES:
        return value
    with _UNKNOWN_SURFACE_LOCK:
        first_report = (
            value not in _unknown_surfaces_reported
            and len(_unknown_surfaces_reported) < _UNKNOWN_SURFACE_REPORT_LIMIT
        )
        if first_report:
            _unknown_surfaces_reported.add(value)
    if first_report:
        try:
            sys.stderr.write(
                f"aiworkhub.mcp_surface: unknown {MCP_SURFACE_ENV}={value[:64]!r}; using "
                f"{MCP_SURFACE_MANAGER!r} (accepted: {', '.join(sorted(MCP_SURFACES))})\n"
            )
            sys.stderr.flush()
        except (OSError, ValueError):
            pass
    return MCP_SURFACE_MANAGER


def _surface_visibility(name: Any, surface: str | None) -> str | None:
    return _tool_metadata.tool_profile_visibility(
        name, mcp_surface() if surface is None else surface
    )


def mcp_tool_callable(name: Any, surface: str | None = None) -> bool:
    """True when the surface (default: the active one) lets a client call ``name`` by exact name."""
    return _surface_visibility(name, surface) is not None


def mcp_tool_listed(name: Any, surface: str | None = None) -> bool:
    """True when the surface (default: the active one) publishes ``name`` in tools/list."""
    return _surface_visibility(name, surface) == _tool_metadata.MCP_VISIBILITY_LISTED


def mcp_unknown_tool_message(name: Any, tools: Mapping[str, Any], surface: str) -> str:
    """Refusal text for a call ``surface`` cannot serve from the ``tools`` registry.

    A tool this server serves under some profile but ``surface`` does not
    expose names the active profile and the profiles that do. Worker-only names
    live on the worker MCP server, and a write-gated tool skipped while writes
    are off is served by no profile, so they, like names no profile knows, get
    the generic text. Suggestions come from what ``surface`` lists.
    """
    listed = [candidate for candidate in tools if mcp_tool_listed(candidate, surface)]
    served_here = isinstance(name, str) and name not in _WRITE_GATE_SKIPPED and (
        name in tools
        or any(
            profile != _tool_metadata.MCP_PROFILE_WORKER
            for profile in _tool_metadata.MCP_TOOL_PROFILES.get(name, {})
        )
    )
    if served_here and not mcp_tool_callable(name, surface):
        return unknown_tool_message(
            name,
            listed,
            active_profile=surface,
            exposing_profiles=tuple(
                profile
                for profile in _tool_metadata.exposing_profiles(name)
                if profile != _tool_metadata.MCP_PROFILE_WORKER
            ),
        )
    return unknown_tool_message(name, listed)


# NF-2026-02521: the one name -> original function registry of every tool this
# process registered (so callable on its surface). The stdlib decorator and the
# SDK decorator both fill it after their mcp_tool_callable gate; a write-gated
# tool skipped at registration never enters it. aiworkhub_manager_call
# dispatches only through it.
_MCP_TOOL_FUNCTIONS: dict[str, Any] = {}


# NF-2026-02993: both backends' tools/call attach a manager's missing wake path.
# server_ext2 loads on the first manager reply, never on a bare import (NF-2026-01988).
def _with_mailbox_notice(result: Any, *, manager_profile: bool) -> Any:
    if not manager_profile:
        return result
    from .server_ext2 import with_mailbox_notice

    return with_mailbox_notice(result, manager_profile=True)


_MCP_SDK_AVAILABLE = True
try:
    if os.environ.get("AIWORKHUB_MCP_STDIO_BACKEND", "").strip().lower() == "stdlib":
        raise ModuleNotFoundError("AIWorkHub bounded stdlib MCP backend selected")
    from mcp.server.fastmcp import FastMCP
except ModuleNotFoundError:
    _MCP_SDK_AVAILABLE = False
    # ------------------------------------------------------------------
    # Bounded, dependency-free MCP stdio fallback.
    #
    # Used automatically whenever the optional `mcp` PyPI package is not
    # importable -- exactly the situation a VS Code-bundled extension-local
    # Python runtime hits when it runs with user/site-packages disabled and
    # no network install. Implements the subset of the MCP stdio wire
    # protocol this server's callers actually use (initialize /
    # notifications/initialized / tools/list / tools/call) as
    # newline-delimited JSON-RPC 2.0 over stdio -- the same framing the real
    # `mcp` package and this repo's own stdio clients already speak, so the
    # extension host and mcp_stdio_client_smoke.py-style clients need no
    # changes to talk to it.
    #
    # Fail-closed by construction: fixed request/response byte caps,
    # structured JSON-RPC errors on any malformed/oversized/unknown input,
    # and tool dispatch only through the fixed name->callable map each
    # `@mcp.tool()` decorator populated at import time -- never
    # eval/exec/dynamic import driven by client-supplied data.
    # ------------------------------------------------------------------

    # NF-2026-00965: the supported-version tuple, the initialize negotiation
    # and the tools/list envelope have one owner, stdio_fastmcp.
    from .stdio_fastmcp import negotiate_protocol_version
    from .stdio_fastmcp import tools_list_result as _stdio_tools_list_result
    from . import mcp_stateless as _stdio_stateless
    _FALLBACK_MAX_LINE_BYTES = 8 * 1024 * 1024
    _FALLBACK_MAX_RESPONSE_BYTES = 8 * 1024 * 1024

    class _StdioProtocolError(Exception):
        """A structured JSON-RPC error to report back to the client."""

        def __init__(self, code: int, message: str):
            super().__init__(message)
            self.code = code
            self.message = message

    class _StdioTransportClosed(SystemExit):
        """The client closed stdout; no further JSON-RPC response is possible."""

    def _stdio_log(event: str, **fields: Any) -> None:
        """Write one bounded structured diagnostic without touching stdout."""

        record = {"component": "aiworkhub.mcp_stdio", "event": event}
        record.update({key: value for key, value in fields.items() if value is not None})
        try:
            sys.stderr.write(json.dumps(record, ensure_ascii=False, default=str)[:4000] + "\n")
            sys.stderr.flush()
        except (BrokenPipeError, OSError):
            pass

    def _stdio_json_type(annotation: Any) -> str:
        if annotation is inspect.Signature.empty:
            return "string"
        origin = typing.get_origin(annotation)
        if origin in (typing.Union, types.UnionType):
            args = [a for a in typing.get_args(annotation) if a is not type(None)]
            return _stdio_json_type(args[0]) if len(args) == 1 else "string"
        if origin in (list, tuple):
            return "array"
        if origin is dict:
            return "object"
        mapping = {str: "string", int: "integer", float: "number", bool: "boolean", list: "array", dict: "object"}
        return mapping.get(annotation, "string")

    def _stdio_json_schema_for_annotation(annotation: Any) -> dict[str, Any]:
        if annotation is Any:
            return {}
        origin = typing.get_origin(annotation)
        if origin is typing.Literal:
            values = list(typing.get_args(annotation))
            result: dict[str, Any] = {"enum": values}
            if values:
                result["type"] = _stdio_json_type(type(values[0]))
            return result
        if origin in (typing.Union, types.UnionType):
            args = [a for a in typing.get_args(annotation) if a is not type(None)]
            if len(args) == 1:
                return _stdio_json_schema_for_annotation(args[0])
        if origin in (list, tuple) or annotation in (list, tuple):
            annotation_args = typing.get_args(annotation)
            item_annotation = annotation_args[0] if annotation_args else Any
            return {
                "type": "array",
                "items": _stdio_json_schema_for_annotation(item_annotation),
            }
        if origin is dict or annotation is dict:
            annotation_args = typing.get_args(annotation)
            value_annotation = annotation_args[1] if len(annotation_args) == 2 else Any
            return {
                "type": "object",
                "additionalProperties": _stdio_json_schema_for_annotation(value_annotation),
            }
        return {"type": _stdio_json_type(annotation)}

    from . import mcp_tool_metadata as _stdio_tool_metadata

    def _stdio_hint_description(annotation: Any) -> str:
        origin = typing.get_origin(annotation)
        if origin is typing.Annotated:
            for meta in reversed(typing.get_args(annotation)[1:]):
                text = getattr(meta, "description", None)
                if isinstance(text, str) and text:
                    return text
        return ""

    def _stdio_strip_annotated(annotation: Any) -> Any:
        """Drop ``Annotated`` metadata the way ``get_type_hints`` without extras does.

        NF-2026-02053: one ``get_type_hints(include_extras=True)`` per tool now
        serves both the JSON type and the Field description. Every container
        the schema walk descends into is rebuilt with stripped arguments, so
        the schema equals the one built from the extras-free hints.
        """
        while typing.get_origin(annotation) is typing.Annotated:
            annotation = typing.get_args(annotation)[0]
        origin = typing.get_origin(annotation)
        if origin in (typing.Union, types.UnionType, list, tuple, dict):
            args = typing.get_args(annotation)
            stripped = tuple(_stdio_strip_annotated(arg) for arg in args)
            if stripped != args:
                if origin in (typing.Union, types.UnionType):
                    return typing.Union[stripped]  # type: ignore[valid-type]
                return origin[stripped]
        return annotation

    def _stdio_resolved_schema(annotation: Any) -> dict[str, Any]:
        return _stdio_json_schema_for_annotation(_stdio_strip_annotated(annotation))

    def _stdio_schema_for(func: Any) -> dict[str, Any]:
        try:
            sig = inspect.signature(func)
        except (TypeError, ValueError):
            return {"type": "object", "properties": {}, "additionalProperties": True}
        # One evaluation per tool: the extras-preserving hints carry both the
        # type (stripped below) and the parameter's own Field description.
        try:
            annotated_hints = typing.get_type_hints(func, include_extras=True)
        except (NameError, TypeError):
            annotated_hints = {}
        # Same sources as mcp_tool_metadata.prepare_registration: a parameter's
        # own Field description wins over its docstring Args entry.
        documented = _stdio_tool_metadata.split_docstring(getattr(func, "__doc__", None))[1]
        properties: dict[str, Any] = {}
        required: list[str] = []
        for pname, param in sig.parameters.items():
            if pname == "self":
                continue
            properties[pname] = _stdio_resolved_schema(
                annotated_hints.get(pname, param.annotation)
            )
            description = _stdio_hint_description(annotated_hints.get(pname)) or documented.get(pname, "")
            if description:
                properties[pname]["description"] = description
            if param.default is inspect.Signature.empty:
                required.append(pname)
        schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
        if required:
            schema["required"] = required
        return schema

    # NF-2026-02053: tools/list rebuilt every schema (two get_type_hints each)
    # on every call. Only the inputSchema is cached, keyed by the callable
    # itself (the key keeps it alive, so an id can never be recycled); a
    # re-registered tool is a new key. Listing filters, descriptions and
    # annotations are re-evaluated on every call, so a profile change is seen
    # at once. Bounded: one entry per callable this process has listed.
    # Hits/misses are counted per schema lookup for tests.
    _STDIO_SCHEMA_CACHE: dict[Any, dict[str, Any]] = {}
    _STDIO_SCHEMA_CACHE_LOCK = threading.Lock()
    _STDIO_TOOLS_LIST_STATS = {"hits": 0, "misses": 0}

    def _stdio_cached_schema_for(func: Any) -> dict[str, Any]:
        import copy

        with _STDIO_SCHEMA_CACHE_LOCK:
            cached = _STDIO_SCHEMA_CACHE.get(func)
            if cached is None:
                _STDIO_TOOLS_LIST_STATS["misses"] += 1
                cached = _stdio_schema_for(func)
                _STDIO_SCHEMA_CACHE[func] = cached
            else:
                _STDIO_TOOLS_LIST_STATS["hits"] += 1
        # A private copy per call: callers own (and may mutate) their result.
        return copy.deepcopy(cached)

    def _stdio_tools_list(tools: dict[str, Any]) -> dict[str, Any]:
        surface = mcp_surface()
        entries = []
        for name, func in tools.items():
            if not mcp_tool_listed(name, surface):
                continue
            text, _ = _stdio_tool_metadata.split_docstring(getattr(func, "__doc__", None))
            description = _stdio_tool_metadata.alias_description(name, text.strip())
            entry: dict[str, Any] = {
                "name": name,
                "description": description,
                "inputSchema": _stdio_cached_schema_for(func),
            }
            annotations = _stdio_tool_metadata.derive_annotations(
                _stdio_tool_metadata.canonical_tool_name(name), description
            )
            if annotations is not None:
                entry["annotations"] = annotations
            entries.append(
                _stdio_tool_metadata.with_always_load(
                    entry, _stdio_tool_metadata.MCP_HOT_SURFACE_MANAGER
                )
            )
        return _stdio_tools_list_result(entries)

    def _stdio_tools_call(tools: dict[str, Any], params: Any) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise _StdioProtocolError(-32602, "invalid_params")
        name = params.get("name")
        surface = mcp_surface()
        if not isinstance(name, str) or name not in tools or not mcp_tool_callable(name, surface):
            raise _StdioProtocolError(-32602, mcp_unknown_tool_message(name, tools, surface))
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise _StdioProtocolError(-32602, "arguments_must_be_object")
        func = tools[name]
        original = arguments
        started = time.monotonic()
        arguments, problem = resolve_tool_arguments(func, arguments)
        if problem:
            raise _StdioProtocolError(-32602, problem)
        missing = missing_required_refusal(func, arguments, original)
        if missing:
            _call_meter.record_call(name, surface, False, started)
            return {"content": [{"type": "text", "text": missing}], "isError": True}
        try:
            result = func(**arguments)
        except Exception as exc:  # tool-level failure -> MCP error content, not a crash
            _call_meter.record_call(name, surface, False, started)
            return {"content": [{"type": "text", "text": str(exc)[:2000]}], "isError": True}
        _call_meter.record_call(name, surface, _call_meter.result_ok(result), started)
        result = _with_mailbox_notice(result, manager_profile=surface == MCP_SURFACE_MANAGER)
        # NF-2026-00715: one copy per result on every surface. No outputSchema is
        # declared, so structuredContent is optional and would only repeat the text.
        text = json.dumps(result, ensure_ascii=False, default=str)
        return {"content": [{"type": "text", "text": text}]}

    def _validate_stdio_rpc_params(method: Any, params: Any, *, request_id: Any) -> dict[str, Any]:
        """Fail closed on non-object params before any child/RPC dispatch."""

        if params is None:
            return {}
        if isinstance(params, dict):
            return params
        reason = (
            "invalid_params:empty_string"
            if params == ""
            else f"invalid_params:non_object:{type(params).__name__}"
        )
        from . import platform_io

        platform_io.record_protocol_alert_from_env(
            "stdio_server", method=method, request_id=request_id, reason=reason
        )
        raise _StdioProtocolError(-32602, reason)

    def _stdio_dispatch(
        name: str,
        tools: dict[str, Any],
        method: Any,
        params: Any,
        instructions: str = "",
        request_id: Any = None,
    ) -> Any:
        params = _validate_stdio_rpc_params(method, params, request_id=request_id)
        # NF-2026-00973: the 2026-07-28 stateless core, server/discover and the
        # Tasks extension have one owner shared with stdio_fastmcp._dispatch.
        return _stdio_stateless.dispatch(
            server_name=name,
            method=method,
            params=params,
            legacy=lambda legacy_method, legacy_params: _stdio_legacy_dispatch(
                name, tools, legacy_method, legacy_params, instructions
            ),
            error_type=_StdioProtocolError,
            tool_available=lambda tool_name: (
                tool_name in tools and mcp_tool_callable(tool_name, mcp_surface())
            ),
            instructions=instructions,
            # NF-2026-02701: tasks/get reads the cheap state-only poll, but only
            # when the status tool is this module's own (never a caller's).
            task_poll=(
                _task_poll_status
                if tools.get(_stdio_stateless.TASK_STATUS_TOOL) is aiworkhub_agent_task_status
                else None
            ),
        )

    def _stdio_legacy_dispatch(
        name: str,
        tools: dict[str, Any],
        method: Any,
        params: dict[str, Any],
        instructions: str = "",
    ) -> Any:
        """The initialize-era dispatcher, unchanged for <=2025-11-25 clients."""
        if method == "initialize":
            result = {
                "protocolVersion": negotiate_protocol_version(params.get("protocolVersion")),
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": name, "version": __version__},
            }
            if instructions:
                result["instructions"] = instructions
            return result
        if method == "notifications/initialized":
            return None
        if method == "ping":
            return {}
        if method == "tools/list":
            return _stdio_tools_list(tools)
        if method == "tools/call":
            return _stdio_tools_call(tools, params)
        if method == "resources/list":
            return {"resources": []}
        if method == "resources/templates/list":
            return {"resourceTemplates": []}
        raise _StdioProtocolError(-32601, f"method_not_found:{method}")

    def _stdio_write_message(stream: Any, message: dict[str, Any]) -> None:
        payload = json.dumps(
            message, ensure_ascii=False, default=str,
        ).encode("utf-8")
        if len(payload) > _FALLBACK_MAX_RESPONSE_BYTES:
            message = {
                "jsonrpc": "2.0",
                "id": message.get("id"),
                "error": {"code": -32603, "message": "response_too_large"},
            }
            payload = json.dumps(message, ensure_ascii=False).encode("utf-8")
        try:
            stream.write(payload + b"\n")
            stream.flush()
        except (BrokenPipeError, OSError) as exc:
            _stdio_log(
                "transport_closed",
                request_id=message.get("id"),
                error_type=type(exc).__name__,
            )
            raise _StdioTransportClosed(0) from exc

    def _run_stdio_fallback_server(
        name: str,
        tools: dict[str, Any],
        instructions: str = "",
        report_progress_tools: typing.Collection[str] = (),
    ) -> None:
        # Read from the binary buffer with an explicit limit.  Calling the
        # text wrapper's unbounded readline() and checking the length only
        # afterwards would already have allocated an arbitrarily large client
        # line.  The one-byte look-ahead detects overflow; the remainder is
        # drained in bounded chunks so the next request keeps its framing.
        from . import platform_io

        stdin = sys.stdin.buffer
        # MCP stdio is a byte protocol.  Writing Unicode JSON through the
        # platform text wrapper makes transport correctness depend on the
        # host locale (for example Windows cp1251 cannot encode Georgian).
        # Always emit explicit UTF-8 bytes and bypass locale transcoding.
        stdout = sys.stdout.buffer
        write_lock = threading.Lock()
        transport_closed = threading.Event()

        def write(message: dict[str, Any]) -> None:
            if transport_closed.is_set():
                return
            try:
                with write_lock:
                    _stdio_write_message(stdout, message)
            except _StdioTransportClosed:
                transport_closed.set()

        def dispatch_request(message: dict[str, Any]) -> None:
            msg_id = message.get("id")
            method = message.get("method")
            params = message.get("params")

            def respond() -> dict[str, Any]:
                try:
                    result = _stdio_dispatch(name, tools, method, params, instructions, msg_id)
                except _StdioProtocolError as exc:
                    return {
                        "jsonrpc": "2.0", "id": msg_id,
                        "error": _stdio_stateless.error_object(exc),
                    }
                except Exception as exc:  # defensive: one request never kills the lane
                    _stdio_log(
                        "request_failed",
                        request_id=msg_id,
                        method=method,
                        error_type=type(exc).__name__,
                    )
                    return {
                        "jsonrpc": "2.0", "id": msg_id,
                        "error": {
                            "code": -32603,
                            "message": f"internal_error:{type(exc).__name__}",
                        },
                    }
                return {"jsonrpc": "2.0", "id": msg_id, "result": result}

            # NF-2026-02055: only an opted-in tools/call that carries a progress
            # token gets a heartbeat. Every other request takes the old path.
            token: str | int | None = None
            if (
                method == "tools/call"
                and isinstance(params, dict)
                and isinstance(params.get("name"), str)
                and params["name"] in report_progress_tools
            ):
                meta = params.get("_meta")
                candidate = meta.get("progressToken") if isinstance(meta, dict) else None
                if isinstance(candidate, (str, int)) and not isinstance(candidate, bool):
                    token = candidate
            stop = threading.Event()
            heartbeat: threading.Thread | None = None
            if token is not None:
                started = time.monotonic()

                def beat() -> None:
                    while not stop.wait(_MCP_PROGRESS_INTERVAL_SECONDS):
                        write({
                            "jsonrpc": "2.0",
                            "method": "notifications/progress",
                            "params": {
                                "progressToken": token,
                                "progress": round(time.monotonic() - started, 3),
                            },
                        })

                heartbeat = threading.Thread(
                    target=beat, name="aiworkhub-mcp-progress", daemon=True,
                )
                heartbeat.start()
            try:
                outgoing = respond()
            finally:
                # Stop and join before the response: no progress follows the result.
                stop.set()
                if heartbeat is not None:
                    heartbeat.join()
            write(outgoing)
            if method == "tools/list" and "result" in outgoing:
                # NF-2026-02053: the deferred startup sweep may begin only once
                # the client holds its first tool listing.
                _mark_first_tools_list_served()
            # NF-2026-02273: hand the request's freed heap back to the OS once
            # the response is on the wire (coalesced, never more than one timer).
            platform_io.schedule_heap_trim()

        # Tool calls may legitimately wait on providers or repository locks.
        # Keep the reader and lightweight status calls serviceable while those
        # calls run, with capacity derived from this host and a conservative
        # upper bound. JSON-RPC permits responses to arrive out of order; the
        # immutable request id remains the exact correlation authority.
        max_workers = max(4, min(32, os.cpu_count() or 4))
        # NF-2026-02273: glibc latches its arena limit once more than
        # arena_test arenas exist, so cap arenas before any tool thread
        # allocates; per-thread arenas otherwise retain freed heap.
        platform_io.cap_malloc_arenas()
        executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="aiworkhub-mcp-tool",
        )
        try:
            while not transport_closed.is_set():
                line = stdin.readline(_FALLBACK_MAX_LINE_BYTES + 1)
                if line == b"":
                    return
                oversized = len(line) > _FALLBACK_MAX_LINE_BYTES
                if oversized and not line.endswith(b"\n"):
                    while True:
                        remainder = stdin.readline(_FALLBACK_MAX_LINE_BYTES + 1)
                        if remainder == b"" or remainder.endswith(b"\n"):
                            break
                if oversized:
                    write({
                        "jsonrpc": "2.0", "id": None,
                        "error": {"code": -32600, "message": "request_too_large"},
                    })
                    continue
                line = line.rstrip(b"\r\n")
                if not line.strip():
                    continue
                try:
                    message = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    write({
                        "jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": "parse_error"},
                    })
                    continue
                if not isinstance(message, dict):
                    write({
                        "jsonrpc": "2.0", "id": None,
                        "error": {"code": -32600, "message": "invalid_request"},
                    })
                    continue
                if "id" not in message:
                    # A JSON-RPC message with no id is a notification: no
                    # response, and side-effect free beyond lifecycle.  Anything
                    # that requires a response -- tools/call above all -- is a
                    # malformed request when it omits its id and must never reach
                    # _stdio_dispatch: under the stdlib backend an id-less
                    # tools/call for a launch tool would start a worker
                    # synchronously inside the read loop and return nothing,
                    # blocking every later request.  Dispatch only genuine
                    # notifications; refuse everything else with an explicit
                    # error so no launch runs.
                    method = message.get("method")
                    if not (isinstance(method, str) and method.startswith("notifications/")):
                        write({
                            "jsonrpc": "2.0", "id": None,
                            "error": {"code": -32600, "message": "id_required"},
                        })
                        continue
                    try:
                        _stdio_dispatch(
                            name,
                            tools,
                            method,
                            message.get("params"),
                            instructions,
                            None,
                        )
                    except Exception as exc:
                        _stdio_log(
                            "notification_failed",
                            method=method,
                            error_type=type(exc).__name__,
                        )
                    continue
                executor.submit(dispatch_request, message)
        finally:
            executor.shutdown(wait=True, cancel_futures=False)

    class FastMCP:  # type: ignore[no-redef]
        """Bounded stdlib MCP stdio server, used when the `mcp` package is absent."""

        def __init__(self, name: str, instructions: str | None = None):
            self.name = name
            self.instructions = str(instructions or "")
            self._tools: dict[str, Any] = {}
            # NF-2026-02055: names registered with report_progress=True get the
            # same progress heartbeat as the SDK path, so a long accept_review is
            # not aborted by the client's idle timeout.
            self._report_progress_tools: set[str] = set()

        def tool(self, *args: Any, **kwargs: Any):
            def decorate(func: Any) -> Any:
                tool_name = str(kwargs.get("name") or func.__name__)
                if not mcp_tool_callable(tool_name):
                    return func
                self._tools[tool_name] = func
                # Only the module's own server fills the shared registry, never a
                # FastMCP a test or embedder builds beside it.
                if self is globals().get("mcp"):
                    _MCP_TOOL_FUNCTIONS[tool_name] = func
                if kwargs.get("report_progress"):
                    self._report_progress_tools.add(tool_name)
                else:
                    self._report_progress_tools.discard(tool_name)
                return func

            return decorate

        @property
        def registered_tools(self) -> list[str]:
            return list(self._tools.keys())

        def run(self) -> None:
            _run_stdio_fallback_server(
                self.name,
                self._tools,
                self.instructions,
                report_progress_tools=self._report_progress_tools,
            )

from . import __version__
from . import accept_commit
from . import accept_failure_cause
from . import agent_tool_instruction_mcp
from . import cli_adapter_readonly_tool
from . import completion_inbox
from . import context_importer
from . import context_writes
from . import cost_ledger
from . import core
from . import dashboard_mcp_app
from . import deepseek_credentials
from . import doctor
from . import evidence_instruments
from . import external_qualification
from . import host_validation_stage
from . import hub_mail
from . import hub_mail_net
from . import hub_resource_queue
from . import launch_queue_contract
from . import launch_queue_persist
from . import known_bug_scanner
from . import learning_commit_store
from . import manager_ai_tools
from . import manager_lane
from . import manager_loop_service
from . import manager_recipe_tools
from . import manager_reply_compact
from . import manager_skill_tools
from . import platform_io
from . import process_launcher
from . import process_launcher_accept_review
from . import process_launcher_evidence
from . import process_launcher_ext8
from . import review_summarizer
from . import runtime_generation
from . import runtime_publish
from . import skill_miner
from . import stale_recovery
from . import task_engine
from . import task_plan
from . import task_reconciler
from . import terminal_log_retention
from . import validation_replay_policy
from . import vscode_lm_activity
from . import worker_ai_tools_mcp
# NF389: single source of truth for bounded provider-call identity and
# provenance. Manager write tools already accept provenance; these re-exports
# make the fail-closed validators available to the Server surface (and tests).
# NF-2026-01988: resolved on first access (PEP 562) so reading them is what
# executes worker_ai_tools_mcp, not importing this module.
_WORKER_TOOL_REEXPORTS = frozenset({"validate_provider_call_id", "validate_provenance"})


def __getattr__(name: str) -> Any:
    if name in _WORKER_TOOL_REEXPORTS:
        return getattr(worker_ai_tools_mcp, name)
    if name == "_TASK_LAUNCH_LOCK":
        # NF-2026-02876: read on first access so a bare import does not execute
        # process_launcher_ext8 (and launch_phase_timing with it).
        return process_launcher_ext8.TASK_LAUNCH_LOCK
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


from . import dependency_autolaunch
from . import quality_evidence
from . import toolchain_registry
from . import quality_calibration
from . import mcp_summary_folds
from . import evidence_paging
from . import server_ext5
from . import manager_card_amend
from . import validation_failed_packet
from . import repo_policy
from . import shared_router
from . import task_templates


try:
    mcp = FastMCP(
        "AIWorkHub MCP",
        instructions=core.MCP_MANAGER_CONTRACT_BANNER,
    )
except TypeError:
    # Older MCP SDKs and deliberately minimal embedders may expose a
    # name-only constructor.  Keep startup fail-open; the identical mandatory
    # contract remains available through aiworkhub_manager_bootstrap.
    mcp = FastMCP("AIWorkHub MCP")

# FastMCP has no version kwarg; clients read serverInfo.version from the low-level server.
_lowlevel_server = getattr(mcp, "_mcp_server", None)
if _lowlevel_server is not None:
    _lowlevel_server.version = __version__

if _MCP_SDK_AVAILABLE and hasattr(mcp, "list_tools"):
    # A minimal embedder without list_tools lists every tool it registered.
    # RM-2026-00078: registration keeps every tool the active profile can call;
    # tools/list publishes only the ones it lists. Filter both the FastMCP method
    # and the low-level handler FastMCP bound to it at construction.
    _sdk_list_tools = mcp.list_tools

    async def _listed_sdk_tools() -> list[Any]:
        surface = mcp_surface()
        return [tool for tool in await _sdk_list_tools() if mcp_tool_listed(tool.name, surface)]

    mcp.list_tools = _listed_sdk_tools  # type: ignore[method-assign]
    if _lowlevel_server is not None:
        _lowlevel_server.list_tools()(_listed_sdk_tools)


# NF-2026-01626: a 15-minute accept outlived the client's 1800 s timeout with
# no sign of life, and the manager took the silence for a cancellation. A
# progress notification resets an MCP client's idle timer, so a tool registered
# with ``report_progress=True`` sends one this often while it runs -- and only
# to a caller that asked for progress with a progressToken.
_MCP_PROGRESS_INTERVAL_SECONDS = 15.0


# NF-2026-02407: the serving backend named in the heap census.
_MCP_BACKEND_NAME = "mcp_sdk" if _MCP_SDK_AVAILABLE else "stdlib"


def _after_sdk_tool_call(tool_name: str, peak_before: int | None) -> None:
    """SDK-backend twin of the stdlib per-response trim; never raises into the reply.

    Logs one bounded line when the call raised the Linux high-water mark by
    ``platform_io.PEAK_RSS_GROWTH_LOG_BYTES`` or more, then schedules the same
    coalesced heap trim the stdlib transport runs after every response.
    """

    try:
        platform_io.note_tool_call_peak(tool_name, peak_before)
    except Exception:  # noqa: BLE001 -- memory accounting never fails a tool call
        pass
    try:
        platform_io.schedule_heap_trim()
    except Exception:  # noqa: BLE001 -- a trim never fails a tool call
        pass


def _heap_managed_sdk_call(
    tool_name: str, function: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    """Run one synchronous SDK tool on its worker thread, then trim on that thread.

    The trim runs off the event loop, so a large ``malloc_trim`` never stalls
    unrelated requests; the tool's own result or exception is returned unchanged.
    """

    try:
        peak_before = platform_io.linux_peak_rss_bytes()
    except Exception:  # noqa: BLE001 -- unreadable /proc only disables the peak line
        peak_before = None
    started, ok = time.monotonic(), False
    try:
        result = function(*args, **kwargs)
        ok = _call_meter.result_ok(result)
    finally:
        _after_sdk_tool_call(tool_name, peak_before)
        _call_meter.record_call(tool_name, mcp_surface(), ok, started)
    return _with_mailbox_notice(result, manager_profile=mcp_surface() == MCP_SURFACE_MANAGER)


if _MCP_SDK_AVAILABLE:
    from .mcp_tool_metadata import prepare_registration

    _sdk_tool_decorator = mcp.tool

    def _progress_reporter() -> Any:
        """The current request's progress sender, or None without a progressToken.

        None as well outside a request context, so such a call takes exactly
        the path it always took.
        """

        try:
            context = mcp.get_context()
            meta = context.request_context.meta
        except (LookupError, ValueError, AttributeError):
            return None
        if meta is None or getattr(meta, "progressToken", None) is None:
            return None
        return context.report_progress

    async def _await_reporting_progress(work: Any, report: Any) -> Any:
        """Await ``work`` and return exactly its result, reporting progress meanwhile.

        The value reported is the elapsed seconds, which only grows, as the
        protocol requires. A notification that cannot be sent ends the
        heartbeat, never the call.
        """

        task = asyncio.ensure_future(work)
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            while report is not None:
                done, _pending = await asyncio.wait(
                    {task}, timeout=_MCP_PROGRESS_INTERVAL_SECONDS
                )
                if done:
                    break
                try:
                    await report(round(loop.time() - started, 3))
                except Exception:  # noqa: BLE001 -- a lost heartbeat never fails the call
                    report = None
            return await task
        finally:
            if not task.done():
                task.cancel()

    def _nonblocking_mcp_tool(*decorator_args: Any, **decorator_kwargs: Any):
        """Register sync MCP tools without blocking the SDK event loop.

        MCP's FastMCP currently awaits async functions but invokes synchronous
        functions inline. AIWorkHub tools are intentionally synchronous and a
        launch/finalization call may take minutes, so inline invocation makes
        unrelated status, dashboard and bootstrap requests time out behind it.
        Register an async adapter while returning the original function to
        preserve direct Python callers and tests.

        ``report_progress=True`` (NF-2026-01626) also heartbeats
        ``notifications/progress`` while the worker thread runs. A call without
        a progressToken is untouched: no notification, same path, same result.
        """

        report_progress = bool(decorator_kwargs.pop("report_progress", False))

        def decorate(function: Any) -> Any:
            tool_name = (
                decorator_kwargs.get("name")
                or (decorator_args[0] if decorator_args else None)
                or getattr(function, "__name__", "")
            )
            if not mcp_tool_callable(tool_name):
                return function
            tool_args, tool_kwargs, signature = prepare_registration(
                function, decorator_args, decorator_kwargs
            )
            register = _sdk_tool_decorator(*tool_args, **tool_kwargs)
            # NF-2026-02521: the original sync function, as the stdlib path holds it.
            _MCP_TOOL_FUNCTIONS[str(tool_name)] = function

            # NF-2026-02407: every SDK tool call reports its high-water growth
            # and schedules the coalesced heap trim, like the stdlib transport.
            heap_tool_name = str(tool_name)

            if inspect.iscoroutinefunction(function):

                @wraps(function)
                async def async_adapter(*args: Any, **kwargs: Any) -> Any:
                    peak_before = platform_io.linux_peak_rss_bytes()
                    started, ok = time.monotonic(), False
                    try:
                        result = await function(*args, **kwargs)
                        ok = _call_meter.result_ok(result)
                        return result
                    finally:
                        _after_sdk_tool_call(heap_tool_name, peak_before)
                        _call_meter.record_call(heap_tool_name, mcp_surface(), ok, started)

                if signature is not None:
                    async_adapter.__signature__ = signature
                register(async_adapter)
                return function

            @wraps(function)
            async def run_in_worker_thread(*args: Any, **kwargs: Any) -> Any:
                report = _progress_reporter() if report_progress else None
                if report is not None:
                    return await _await_reporting_progress(
                        asyncio.to_thread(
                            _heap_managed_sdk_call, heap_tool_name, function, args, kwargs
                        ),
                        report,
                    )
                return await asyncio.to_thread(
                    _heap_managed_sdk_call, heap_tool_name, function, args, kwargs
                )

            if signature is not None:
                run_in_worker_thread.__signature__ = signature
            register(run_in_worker_thread)
            return function

        return decorate

    # All following @mcp.tool registrations use the non-blocking adapter.
    # The stdlib fallback has its own bounded executor above and keeps the
    # original synchronous registration path.
    mcp.tool = _nonblocking_mcp_tool  # type: ignore[method-assign]


_TASK_LIFECYCLE_WRITE_LOCK = threading.RLock()


def _serialize_task_lifecycle_write(function: Any) -> Any:
    """Serialize state-changing task operations within one MCP server.

    FastMCP may dispatch synchronous tools concurrently.  Keeping the complete
    task lifecycle mutation and its result construction under one re-entrant
    lock prevents overlapping create/claim/review/finalize calls from racing
    on a shared stdio session.  SQLite transactions remain the cross-process
    authority; this lock is the per-server ordering boundary.  A write that
    names a card this server is accepting is refused (NF-2026-02587).
    """

    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        with _TASK_LIFECYCLE_WRITE_LOCK:
            return _accepting_card_refusal(kwargs) or function(*args, **kwargs)

    return wrapped


# NF-2026-02587: accepts never take the lifecycle lock.  Under it every reject,
# create, convert, finding disposal and finalization retry queued behind an
# accept's validation (py-spy: a reject parked 1801 s, to the MCP timeout, while
# the auto-accept lane ran neighbour tests).
# NF-2026-02661: nor does the accept tool hold one server-wide lock for its
# whole run any more: that queued every card's accept behind one card's
# combined-tree validation (median ~300 s, up to 1571 s).  Two accept locks:
# - a per-card lock (``_CardAcceptLock``): two accepts of the SAME task_id
#   exclude each other;
# - ``_TASK_ACCEPT_LOCK``, the canonical-tree section: promotion and the
#   ``git commit --only`` of the promoted paths on the one canonical tree.  The
#   tool enters it only when its accept reaches promotion, after its unlocked
#   validation (``process_launcher_accept_review.promotion_section_bound``),
#   and leaves it after its accept commit (``_CanonicalTreeSection``), so
#   accepts of different cards validate concurrently.  The auto-accept lane's
#   ``_TaskAcceptScope`` holds it across its whole accept, so the lane and the
#   tool never promote or commit concurrently.
# The card being accepted is registered under the lifecycle lock, so a write
# that names it either committed before the accept began (and accept_review
# sees that state) or is refused; it never interleaves with the accept.
# Lock order is card -> canonical -> lifecycle -> launch (the tool enters the
# canonical section holding no lifecycle lock); nothing holding the lifecycle
# lock takes an accept lock.  ``_ACCEPT_REGISTRY_LOCK`` is a leaf: it guards
# the maps below and is never held while waiting on any other lock.
_TASK_ACCEPT_LOCK = threading.RLock()
_ACCEPT_REGISTRY_LOCK = threading.Lock()
# task_id -> accepts of it running in this server.  Incremented under the
# lifecycle lock; every change is made holding the registry lock.
_ACCEPTING_TASK_IDS: dict[str, int] = {}
_ACCEPTING_TASK_ARGUMENTS = ("task_id", "target_task_id")
# NF-2026-02659: the accept tool waits at most this long for each accept lock
# -- its card's, then the canonical-tree section -- and then answers
# ``accept_busy`` naming the holder.  Measured: a hung combined-tree validation
# held the accept lock 3.6 h and every later accept_review queued on it with no
# reply.  The auto-accept lane and a detached accept job (NF-2026-02825) still
# wait without bound: neither has a caller waiting on the reply.
ACCEPT_LOCK_WAIT_SECONDS = 60.0
# task_id -> time.time() its accept registration began; reported by accept_busy.
_ACCEPT_SCOPE_SINCE: dict[str, float] = {}
# task_id -> time.time() it entered the canonical-tree section.
_CANONICAL_SECTION_SINCE: dict[str, float] = {}


def _accepting_card_refusal(kwargs: dict[str, Any]) -> dict[str, Any] | None:
    """The refusal for a lifecycle write that names a card this server is accepting.

    In-process only: it cannot see a detached accept job of another server
    process. ``core.reject_review`` therefore also reads the job directory
    (``accept_job.reject_refusal``, NF-2026-02634) and refuses with
    ``accept_in_progress:<request_id>`` across processes.
    """
    for name in _ACCEPTING_TASK_ARGUMENTS:
        task_id = kwargs.get(name)
        if isinstance(task_id, str) and _ACCEPTING_TASK_IDS.get(task_id):
            return {
                "ok": False,
                "error": "accept_in_progress_for_task",
                "task_id": task_id,
                "hint": "this card is being accepted; retry after that accept returns",
            }
    return None


def _register_accepting(task_id: str) -> None:
    with _TASK_LIFECYCLE_WRITE_LOCK, _ACCEPT_REGISTRY_LOCK:
        _ACCEPTING_TASK_IDS[task_id] = _ACCEPTING_TASK_IDS.get(task_id, 0) + 1
        _ACCEPT_SCOPE_SINCE.setdefault(task_id, time.time())


def _unregister_accepting(task_id: str) -> None:
    # Not under the lifecycle lock: a write that still reads the card as
    # accepting is only refused, and an accept's reply never waits on one.
    with _ACCEPT_REGISTRY_LOCK:
        remaining = _ACCEPTING_TASK_IDS.get(task_id, 1) - 1
        if remaining > 0:
            _ACCEPTING_TASK_IDS[task_id] = remaining
        else:
            _ACCEPTING_TASK_IDS.pop(task_id, None)
            _ACCEPT_SCOPE_SINCE.pop(task_id, None)


def _accept_busy_reply(
    task_id: str, *, phase: str, holders: dict[str, float], started: float, hint: str
) -> dict[str, Any]:
    now = time.time()
    return {
        "ok": False,
        "error": "accept_busy",
        "phase": phase,
        "task_id": task_id,
        "accepting_task_ids": sorted(holders),
        "held_seconds": {task: round(now - at, 1) for task, at in sorted(holders.items())},
        "waited_seconds": round(time.monotonic() - started, 1),
        "hint": hint,
    }


def _timed_acquire(lock: Any, wait_seconds: float | None) -> bool:
    """``lock.acquire`` bounded by ``wait_seconds``; None waits without bound."""
    if wait_seconds is None:
        return bool(lock.acquire())
    return bool(lock.acquire(timeout=max(0.0, float(wait_seconds))))


class _CardLockEntry:
    __slots__ = ("lock", "users")

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.users = 0


# task_id -> its accept lock.  An entry lives only while a thread holds or
# waits on it, so the map is bounded by the accepts in flight.
_TASK_ACCEPT_CARD_LOCKS: dict[str, _CardLockEntry] = {}


class _CardAcceptLock:
    """Hold ``task_id``'s accept lock, waiting at most ``wait_seconds`` (None: unbounded)."""

    def __init__(self, task_id: str, wait_seconds: float | None) -> None:
        self.task_id = str(task_id)
        with _ACCEPT_REGISTRY_LOCK:
            entry = _TASK_ACCEPT_CARD_LOCKS.get(self.task_id)
            if entry is None:
                entry = _TASK_ACCEPT_CARD_LOCKS[self.task_id] = _CardLockEntry()
            entry.users += 1
        self._entry: _CardLockEntry | None = entry
        self.held = False
        try:
            self.held = _timed_acquire(entry.lock, wait_seconds)
        finally:
            if not self.held:
                self._drop()

    def _drop(self) -> None:
        entry, self._entry = self._entry, None
        if entry is None:
            return
        with _ACCEPT_REGISTRY_LOCK:
            entry.users -= 1
            if entry.users <= 0 and _TASK_ACCEPT_CARD_LOCKS.get(self.task_id) is entry:
                del _TASK_ACCEPT_CARD_LOCKS[self.task_id]

    def release(self) -> None:
        entry = self._entry
        try:
            if self.held and entry is not None:
                self.held = False
                entry.lock.release()
        finally:
            self._drop()


def _enter_canonical_section(task_id: str, wait_seconds: float | None) -> bool:
    if not _timed_acquire(_TASK_ACCEPT_LOCK, wait_seconds):
        return False
    with _ACCEPT_REGISTRY_LOCK:
        _CANONICAL_SECTION_SINCE.setdefault(task_id, time.time())
    return True


def _leave_canonical_section(task_id: str) -> None:
    try:
        with _ACCEPT_REGISTRY_LOCK:
            _CANONICAL_SECTION_SINCE.pop(task_id, None)
    finally:
        _TASK_ACCEPT_LOCK.release()


class HostCheckRefused(RuntimeError):
    """NF-2026-01018: the auto-accept lane's accept is held by the task's host check."""

    def __init__(self, refusal: dict[str, Any]) -> None:
        super().__init__(f"{refusal.get('error')}:{refusal.get('detail')}")
        self.refusal = refusal


class _TaskAcceptScope:
    """The auto-accept lane's scope: its card's lock, the canonical-tree section
    for the whole accept, and the card announced to lifecycle writes."""

    def __init__(self, task_id: str) -> None:
        self._task_id = str(task_id)
        self._card: _CardAcceptLock | None = None

    def __enter__(self) -> None:
        card = _CardAcceptLock(self._task_id, None)
        try:
            _enter_canonical_section(self._task_id, None)
            try:
                _register_accepting(self._task_id)
            except BaseException:
                _leave_canonical_section(self._task_id)
                raise
        except BaseException:
            card.release()
            raise
        self._card = card
        from . import host_job

        # NF-2026-01018: checked holding the section, so no gate can slip in after it.
        held = host_job.host_check_refusal(self._task_id)
        if held is not None:
            self.__exit__(None, None, None)
            raise HostCheckRefused(held)

    def __exit__(self, *exc_info: Any) -> None:
        card, self._card = self._card, None
        try:
            _unregister_accepting(self._task_id)
        finally:
            try:
                _leave_canonical_section(self._task_id)
            finally:
                if card is not None:
                    card.release()


class _TaskAcceptRegistration:
    """Announce a card to lifecycle writes for the block (the accept tool's run)."""

    def __init__(self, task_id: str) -> None:
        self._task_id = str(task_id)

    def __enter__(self) -> None:
        _register_accepting(self._task_id)

    def __exit__(self, *exc_info: Any) -> None:
        _unregister_accepting(self._task_id)


class _AcceptLockClaim:
    """Take ``task_id``'s accept lock within ``wait_seconds``, or say which accept holds it.

    Only another accept of the same card is waited on.  The card lock is
    re-entrant, so a ``_TaskAcceptScope`` of that card entered under this claim
    takes it again at once; leaving the claim gives the claim back.
    """

    def __init__(self, task_id: str, wait_seconds: float | None) -> None:
        started = time.monotonic()
        self._card = _CardAcceptLock(task_id, wait_seconds)
        self.busy: dict[str, Any] | None = None
        if not self._card.held:
            card = self._card.task_id
            with _ACCEPT_REGISTRY_LOCK:
                holders = {card: _ACCEPT_SCOPE_SINCE.get(card, time.time())}
            self.busy = _accept_busy_reply(
                card, phase="card", holders=holders, started=started,
                hint="another accept of this card holds its accept lock; retry after it"
                " returns, and when held_seconds is far past a normal accept inspect its"
                " validation (aiworkhub_manager_resource_status host_slots)",
            )

    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc_info: Any) -> None:
        self._card.release()


class _CanonicalTreeSection:
    """The accept tool's canonical-tree section, entered when its accept promotes.

    ``enter`` is bound as ``process_launcher_accept_review``'s promotion section
    and may also be called before the accept commit; it is idempotent.  It
    waits at most ``wait_seconds`` for ``_TASK_ACCEPT_LOCK`` and otherwise
    answers ``accept_busy`` (phase ``promotion``) naming the holder.  The
    section is left when the ``with`` block ends -- after the accept commit --
    in the thread that entered it.
    """

    def __init__(self, task_id: str, wait_seconds: float | None) -> None:
        self._task_id = str(task_id)
        self._wait_seconds = wait_seconds
        self.held = False

    def enter(self) -> dict[str, Any] | None:
        if self.held:
            return None
        started = time.monotonic()
        if _enter_canonical_section(self._task_id, self._wait_seconds):
            self.held = True
            return None
        with _ACCEPT_REGISTRY_LOCK:
            holders = dict(_CANONICAL_SECTION_SINCE)
        return _accept_busy_reply(
            self._task_id, phase="promotion", holders=holders, started=started,
            hint="this card validated, but another accept holds the canonical-tree"
            " section (promotion and accept commit); nothing was promoted, retry"
            " after it returns",
        )

    def leave(self) -> None:
        """Leave the section if entered; idempotent."""
        if self.held:
            self.held = False
            _leave_canonical_section(self._task_id)

    def __enter__(self) -> _CanonicalTreeSection:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.leave()


# NF-2026-02570: launches never wait on the lifecycle lock.  Under it every
# launch queued behind an accept's validation (measured up to 15 min, auto-accept
# lane included), so one card launched per accept.  The claim is an atomic SQLite
# pending->processing transition, which stays the authority.
# NF-2026-02861: nor on each other's provisioning.  The launcher takes this lock
# only to decide one admission (concurrency and provider slot, duplicate task)
# and append its ``starting`` reservation; preflight, workspace provisioning,
# packet build, claim and spawn run outside it.  The write-scope collision guard
# stays in preflight: launched cards never collide with each other, only with an
# in-place writer, so no concurrent launch can change its verdict.
# Lock order is lifecycle -> launch only (needfix_convert launch=true); nothing
# that holds this lock takes the lifecycle lock, so the pair cannot deadlock.
# ponytail: a launch may now overlap an amend of the same pending card; the
# claim's state check decides which one wins.
# NF-2026-02876: ``_TASK_LAUNCH_LOCK`` is served by this module's ``__getattr__``
# (it is process_launcher_ext8.TASK_LAUNCH_LOCK) so a bare import does not
# execute ext8 and launch_phase_timing; no code here reads it as a bare global.


# NF-2026-02573: aiworkhub_task_reject_review(relaunch=true) blocked ~30 min to an
# MCP timeout.  Root cause: the reject ran its relaunch inside the lifecycle lock
# its decorator holds, so -- unlike aiworkhub_agent_launch_task since
# NF-2026-02570 -- that launch was serialized behind every lifecycle write
# (an accept's validation holds the lock up to 15 min) and in turn blocked them
# all while manager.launch prepared the worktree and bundle.  The reject now
# commits under the lock, the lock is released, and only then the relaunch runs,
# with its reply bounded by this many seconds (the launch itself is never cut).
_RELAUNCH_REPLY_BOUND_SECONDS = 20.0
_PENDING_RELAUNCH_KEY = "_nf02573_pending_relaunch"


def _serialize_reject_then_relaunch(function: Any) -> Any:
    """Lifecycle-lock a reject, then run its recorded relaunch with the lock released.

    The wrapped reject records ``(task_id, adapter_id)`` under
    ``_PENDING_RELAUNCH_KEY`` instead of launching; it is popped here and
    replaced by the bounded ``relaunch`` reply, so the private key never leaves.
    """

    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        with _TASK_LIFECYCLE_WRITE_LOCK:
            receipt = _accepting_card_refusal(kwargs) or function(*args, **kwargs)
        pending = (
            receipt.pop(_PENDING_RELAUNCH_KEY, None) if isinstance(receipt, dict) else None
        )
        if pending is not None:
            task_id, adapter_id = pending
            receipt["relaunch"] = _bounded_relaunch_after_reject(
                task_id, adapter_id=adapter_id
            )
        return receipt

    return wrapped


_WRITE_GATE_SKIPPED: set[str] = set()


def _write_gated_tool(*args: Any, **kwargs: Any) -> Any:
    """Register an MCP tool only while ``core.writes_allowed()`` is true.

    Mirrors ``@mcp.tool(...)`` but, when writes are not allowed, skips SDK/
    stdio registration entirely instead of registering and refusing at call
    time -- so the tool is absent from ``tools/list`` for read-only sessions.
    The function itself is always returned unwrapped and directly callable
    by internal Python callers and tests either way. A skipped name is recorded
    so an off-profile refusal never points at a profile that cannot serve it.
    """

    def decorate(function: Any) -> Any:
        if core.writes_allowed():
            return mcp.tool(*args, **kwargs)(function)
        _WRITE_GATE_SKIPPED.add(str(kwargs.get("name") or function.__name__))
        return function

    return decorate


def deprecated_alias_delegate(
    alias: str, canonical_function: Any, record: Mapping[str, Any] | None = None
) -> Any:
    """Thin delegate that serves deprecated ``alias`` by calling ``canonical_function``.

    ``record`` defaults to ``MCP_TOOL_ALIASES[alias]`` (KeyError for a name the
    table does not mark, so an unrecorded alias cannot be built). Its
    ``bound_kwargs`` are merged under the caller's kwargs (the caller wins), and
    a dict reply gains ``deprecated_alias: {alias, canonical, remove_in}``; any
    other reply passes through unchanged. The canonical body stays the one
    implementation: the delegate owns no logic of its own.
    """

    if record is None:
        record = _tool_metadata.MCP_TOOL_ALIASES[alias]
    missing = [key for key in _tool_metadata.MCP_ALIAS_RECORD_KEYS if key not in record]
    if missing:
        raise ValueError(f"alias {alias} record is missing {missing}")
    bound = dict(record["bound_kwargs"] or {})
    stamp = {"alias": alias, "canonical": str(record["canonical"]), "remove_in": str(record["remove_in"])}

    @wraps(canonical_function)
    def delegate(*args: Any, **kwargs: Any) -> Any:
        reply = canonical_function(*args, **{**bound, **kwargs})
        if isinstance(reply, dict):
            reply = {**reply, _tool_metadata.MCP_ALIAS_REPLY_KEY: dict(stamp)}
        return reply

    delegate.__name__ = alias
    delegate.__qualname__ = alias
    return delegate


def register_deprecated_alias(
    alias: str,
    canonical_function: Any,
    record: Mapping[str, Any] | None = None,
    *,
    registrar: Any = None,
) -> Any:
    """Register ``alias`` as a deprecated_alias_delegate on ``registrar`` (default ``mcp.tool``).

    The profile table still decides whether the alias is callable or listed on
    the active surface; the delegate is returned for direct Python callers.
    """

    delegate = deprecated_alias_delegate(alias, canonical_function, record)
    (registrar or mcp.tool)(name=alias)(delegate)
    return delegate


# ---------------------------------------------------------------------------
# Mutation receipts.
#
# Measured over 27 manager sessions: aiworkhub_task_reject_review replied with
# p50 17.8 KB (13% of every manager tool-result byte), ~80% of it an echo of
# what the manager had just typed -- the reason twice (in the ``command`` argv
# and in review_feedback.instruction), the card fields it authored at create,
# and per-file hash baselines. task_create p50 7.4 KB with 85% of stdout
# echoing the call's own input; needfix_add 75% echo. Nothing echoed is a
# decision input: the write already happened, the model holds every string it
# sent, and the card is one task_show away. Only the server-derived facts are
# new, so the wrappers below answer with those. ``core.*`` keeps returning its
# CLI-shaped envelope for every internal caller; the projection is done here,
# at the MCP boundary, and the decision authority is unchanged.
# ---------------------------------------------------------------------------
_ENVELOPE_KEYS = frozenset({"ok", "returncode", "command", "stdout", "stderr"})
_CARD_INCLUDE_MODES = ("none", "summary", "full")
_STATUS_DETAIL_MODES = ("summary", "evidence", "full")
_CARD_DETAIL_MODES = ("brief", "summary", "evidence", "full")
CardInclude = Literal["none", "summary", "full"]
StatusDetail = Literal["summary", "evidence", "full"]
CardDetail = Literal["brief", "summary", "evidence", "full"]
# NF-2026-01021: review_packet / accept_review reply detail; one vocabulary,
# the refusal tuple derived from the Literal the MCP schema exposes.
ReplyDetail = Literal["summary", "full"]
_REPLY_DETAIL_MODES: tuple[str, ...] = typing.get_args(ReplyDetail)
InfrastructureFailureCategory = Literal[
    "validation_environment",
    "provider_runtime",
    "dependency_or_route",
    "cancellation_or_timeout",
    "base_drift",
]


def _envelope_card(result: Any) -> dict[str, Any] | None:
    """Return the card a CLI-shaped envelope carries as JSON in ``stdout``."""

    if not isinstance(result, dict):
        return None
    stdout = result.get("stdout")
    if not isinstance(stdout, str) or not stdout.lstrip().startswith("{"):
        return None
    try:
        card = json.loads(stdout)
    except ValueError:
        return None
    return card if isinstance(card, dict) else None


def _card_identity(card: Mapping[str, Any]) -> dict[str, Any]:
    canonical = json.dumps(card, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return {"card_sha256": hashlib.sha256(canonical).hexdigest(), "card_bytes": len(canonical)}


def _card_review_state(card: Mapping[str, Any]) -> dict[str, Any]:
    """``reject_count``/``reject_cap``/``required_reviewer_lenses`` (NF-2026-02241).

    The process manager is resolved only when the card names a review request
    whose required lenses need the reviewer ledger.
    """
    try:
        repo: Any = core.repo_root()
    except Exception:  # noqa: BLE001 -- reported as unavailable, never as zero
        repo = None
    return manager_card_amend.review_state_fields(
        card, repo=repo, manager=process_launcher.default_manager
    )


def _task_poll_state(status: Mapping[str, Any]) -> dict[str, Any]:
    """The facts ``mcp_stateless.task_status_for`` maps, and nothing derived.

    NF-2026-02701: an MCP tasks/get poll reads this instead of the brief reply,
    whose reviewer-lens state took 91% of a polling server's CPU (py-spy).
    """
    poll = {key: status[key] for key in ("ok", "request_id", "task_id", "state") if key in status}
    card = status.get("task_card")
    if isinstance(card, Mapping):
        poll["task_card"] = {"status": card.get("status")}
    poll["detail"] = "state"
    return poll


def _task_poll_status(request_id: str) -> Any:
    """The state-only read ``mcp_stateless`` uses for a tasks/get poll.

    NF-2026-02701: private on purpose -- a ``detail`` value on the status tool
    would change its frozen MCP input schema. A refused or unknown request is
    returned unchanged so the poll still maps it to the protocol refusal.
    """

    result = process_launcher.default_manager().status(request_id)
    if not isinstance(result, dict) or not result.get("ok"):
        return result
    return _task_poll_state(result)


def _card_view(card: Mapping[str, Any], include_card: str) -> dict[str, Any] | None:
    if include_card == "full":
        return dict(card)
    if include_card == "summary":
        return core.summarize_evidence(core.summarize_card_baselines(dict(card)))
    return None


# NF-2026-01447: the card bodies the manager itself authored moments earlier.
# Measured 2026-10-09 over 6 manager transcripts (3.13 MB of AIWorkHub tool
# results): aiworkhub_task_show avg 11.5 KB/call, aiworkhub_agent_task_status
# avg 11 KB (max 33 KB), and one aiworkhub_task_retry_terminal reply of 67,395
# chars -- dominated by review_feedback (an 8 KB instruction plus up to 256
# predecessor paths), the recovery feedback and the audit history. Folded to
# the identity core already computes plus the counts a manager reads; the exact
# text stays one detail="evidence"/detail="full" call away.
_CARD_MANAGER_BODY_KEYS = ("review_feedback", "recovery_feedback", "history")
_CARD_MANAGER_BODY_FACTS = ("schema_id", "predecessor_request_id", "reason_identity")
_CARD_MANAGER_BODY_LISTS = ("predecessor_changed_paths", "residual_identities")


def _fold_card_manager_bodies(card: Any) -> Any:
    """Fold the manager-authored card bodies to identity plus their counts."""

    if not isinstance(card, dict):
        return card
    result = dict(card)
    for key in _CARD_MANAGER_BODY_KEYS:
        value = result.get(key)
        if not isinstance(value, (dict, list)) or not value:
            continue
        size, digest = core._evidence_identity(value)
        folded: dict[str, Any] = {"summarized": True, "bytes": size, "sha256": digest}
        if isinstance(value, list):
            folded["count"] = len(value)
        else:
            for fact in _CARD_MANAGER_BODY_FACTS:
                if fact in value:
                    folded[fact] = value[fact]
            # Counted only for a body that actually carries the list. A
            # recovery delta has no predecessor paths, and reporting 0 for
            # one it never had would read as "measured and empty".
            for listed in _CARD_MANAGER_BODY_LISTS:
                if listed in value:
                    folded[f"{listed}_count"] = len(value[listed] or [])
        result[key] = folded
    return result


def _review_findings_count(card: Any) -> int | None:
    """Count the reviewer findings a card records, or None when it records none.

    The findings live inside the ``quality_gate`` evidence blob that
    ``core.summarize_evidence`` folds to identity, so a compact render would
    otherwise lose the one number a manager reads them for. A card with no
    reviewer reports answers None and the key is omitted rather than reported
    as 0: an unmeasured review is not a clean one.
    """

    node: Any = card
    for key in ("terminal_review", "evidence", "quality_gate", "quality_verdict"):
        if not isinstance(node, Mapping):
            return None
        node = node.get(key)
    reports = node.get("reviewer_reports") if isinstance(node, Mapping) else None
    if not isinstance(reports, list):
        return None
    return sum(
        len(report.get("findings") or [])
        for report in reports
        if isinstance(report, Mapping)
    )


# NF-2026-01447: a convert preview echoed the whole signed plan at ~6 KB, and
# the manager resent it twice more because convert refused ``plan_digest``
# alone (measured on NF-2026-01452). The plan body folds to the facts the
# commit decision turns on; ``plan_digest`` itself is already a top-level key.
def _needfix_plan_receipt(reply: Any, *, include_plan: bool, tool: str) -> Any:
    """Fold a conversion preview/commit receipt's plan body to its facts."""

    if not isinstance(reply, dict) or include_plan:
        return reply
    plan = reply.get("task_plan")
    if not isinstance(plan, Mapping) or not plan:
        return reply
    size, digest = core._evidence_identity(dict(plan))
    projected = dict(reply)
    projected["task_plan"] = {
        "summarized": True,
        "bytes": size,
        "sha256": digest,
        "title": plan.get("title"),
        "runner": plan.get("runner"),
        "topic": plan.get("topic"),
        "work_kind": plan.get("work_kind"),
        "allowed_writes_count": len(plan.get("allowed_writes") or []),
        "required_outputs_count": len(plan.get("required_outputs") or []),
    }
    projected["plan_request"] = {"tool": tool, "include_plan": True}
    return projected


# NF-2026-01920: needfix_preview_convert failed 20-23% of calls on shape errors
# a manager then fixed by hand and resent. The fills are deterministic for one
# routing catalog, and needfix_convert applies the same normalization to a
# resent plan, so ``plan_digest`` always binds the normalized plan.
_WORKFORCE_RANK_KINDS = frozenset({"mechanical", "code", "research", "linguistic", "review"})
_WORKFORCE_RANK_RISKS = frozenset({"low", "medium", "high", "critical"})
_NEEDFIX_FILL_SOURCE_RANK = "workforce_rank:top1"


def _needfix_merged_card(needfix_id: str, plan: Mapping[str, Any]) -> Mapping[str, Any]:
    """The card conversion builds: the NeedFix scope base with ``plan`` laid over it.

    Mirrors ``needfix_store.normalize_task_plan``: ``default_task_card`` supplies
    allowed_writes, read_first, validation and ``task_type='code'`` from the
    NeedFix scope_files, and every plan field wins. If the snapshot cannot be
    read, the raw plan is returned so the rank degrades to today's behaviour and
    never raises.
    """

    try:
        card = dict(needfix_store.default_task_card(
            needfix_store.get_needfix(core.repo_root(), needfix_id)
        ))
    except Exception:  # noqa: BLE001 - any unreadable snapshot falls back to the raw plan
        # Unchanged pre-merge behaviour: a required output is a path the card
        # writes, so a plan that omits allowed_writes still ranks over its outputs.
        fallback = dict(plan)
        fallback["allowed_writes"] = [
            item
            for field in ("allowed_writes", "required_outputs")
            for item in (plan.get(field) if isinstance(plan.get(field), (list, tuple)) else ())
        ]
        return fallback
    card.update(plan)
    if "read_only" not in plan and card.get("read_only") and (
        card.get("allowed_writes") or card.get("required_outputs")
    ):
        card["read_only"] = False
    if card.get("read_only") is True:
        for field in ("allowed_writes", "required_outputs", "validation"):
            card.pop(field, None)
    return card


def _needfix_rank_risk_tier(card: Mapping[str, Any]) -> str:
    """The tier core.create_task will derive for ``card``; a declared tier is a floor.

    Same two quality_evidence calls create makes, over the card's own
    task_type, validation, read_only and allowed_writes. If the derivation
    cannot run, the declared tier or ``medium`` is kept.
    """

    declared = card.get("risk_tier")
    declared = declared if declared in _WORKFORCE_RANK_RISKS else None
    writes = card.get("allowed_writes")
    validation = card.get("validation")
    try:
        signals = quality_evidence.derive_risk_signals(
            {
                "task_type": card.get("task_type"),
                "validation": validation if isinstance(validation, (list, tuple)) else [],
                "read_only": card.get("read_only"),
            },
            list(writes) if isinstance(writes, (list, tuple)) else [],
        )
        return quality_evidence.resolve_risk_profile(
            declared or quality_evidence.RISK_LOW, signals=signals
        )["effective_tier"]
    except (quality_evidence.MalformedConfigError, TypeError, ValueError):
        return declared or "medium"


# NF-2026-02302: when no candidate has a decided outcome every worker shares the
# conservative prior, so "cheapest estimated cost" alone picks the runner and
# every converted card landed on the cheapest tier regardless of difficulty.
_NEEDFIX_FILL_SOURCE_RANK_PRIOR_ONLY = "workforce_rank:prior_only_mid_tier"
_NEEDFIX_CONTRACT_FILL_SOURCE_KEY = "runner_fill_source"


def _needfix_candidate_sample_count(candidate: Mapping[str, Any]) -> int:
    components = candidate.get("score_components")
    if not isinstance(components, Mapping):
        return 0
    try:
        return int(components.get("sample_count") or 0)
    except (TypeError, ValueError):
        return 0


def _needfix_candidate_cost(candidate: Mapping[str, Any]) -> float | None:
    components = candidate.get("score_components")
    cost = components.get("estimated_cost_usd") if isinstance(components, Mapping) else None
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        return None
    return float(cost)


# The only exclusion a prior-only ranking can earn without a hard fault: the
# conservative prior (0.5) sits under the requested quality floor, so EVERY
# candidate carries this reason. It is not evidence against the route.
_NEEDFIX_PRIOR_FLOOR_EXCLUSION_REASON = "observed_or_prior_quality_below_floor"


def _needfix_candidate_usable_for_prior_only_fill(candidate: Mapping[str, Any]) -> bool:
    """True for a launchable candidate; a prior-driven floor exclusion alone is tolerated.

    Any other exclusion (unavailable, credentials, capability, ...) is a hard
    reason. An excluded candidate with no named reasons is refused (fail closed).
    """

    runner = candidate.get("execution_runner")
    if not (isinstance(runner, str) and runner.strip()):
        return False
    if not candidate.get("excluded"):
        return True
    reasons = candidate.get("exclusion_reasons")
    if not isinstance(reasons, (list, tuple)) or not reasons:
        return False
    return all(reason == _NEEDFIX_PRIOR_FLOOR_EXCLUSION_REASON for reason in reasons)


def _needfix_prior_only_mid_tier_contract(
    ranked: Mapping[str, Any], contract: Mapping[str, Any]
) -> Mapping[str, Any]:
    """``contract`` re-pointed at the best candidate above the cheapest cost tier.

    Applies only when EVERY usable candidate rests on the conservative prior
    alone (``score_components.sample_count`` 0). Candidates excluded solely by
    the prior-driven quality floor stay usable; candidates excluded for any
    other reason are skipped. The first usable candidate in rank order whose
    known ``estimated_cost_usd`` exceeds the minimum among the usable
    candidates is chosen. An unknown cost never counts as a higher tier. When no
    such candidate exists, or it is the top-1 runner already, ``contract`` is
    returned unchanged.
    """

    candidates = [
        item
        for item in (ranked.get("candidates") or ())
        if isinstance(item, Mapping) and _needfix_candidate_usable_for_prior_only_fill(item)
    ]
    if not candidates or any(_needfix_candidate_sample_count(item) != 0 for item in candidates):
        return contract
    costs = [cost for cost in map(_needfix_candidate_cost, candidates) if cost is not None]
    if not costs:
        return contract
    floor_cost = min(costs)
    for item in candidates:
        cost = _needfix_candidate_cost(item)
        if cost is not None and cost > floor_cost:
            if item["execution_runner"] == contract.get("runner"):
                return contract
            return {
                **contract,
                "runner": item["execution_runner"],
                "adapter_id": item.get("adapter_id"),
                "model": item.get("model"),
                _NEEDFIX_CONTRACT_FILL_SOURCE_KEY: _NEEDFIX_FILL_SOURCE_RANK_PRIOR_ONLY,
            }
    return contract


def _needfix_rank_launch_contract(needfix_id: str, plan: Mapping[str, Any]) -> Mapping[str, Any]:
    card = _needfix_merged_card(needfix_id, plan)
    task_type = card.get("task_type")
    try:
        ranked = manager_ai_tools.workforce_rank(
            task_id=f"needfix-{needfix_id}",
            kinds=[task_type if task_type in _WORKFORCE_RANK_KINDS else "code"],
            risk=_needfix_rank_risk_tier(card),
        )
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return {}
    contract = ranked.get("launch_contract") if isinstance(ranked, Mapping) else None
    if not isinstance(contract, Mapping):
        return {}
    return _needfix_prior_only_mid_tier_contract(ranked, contract)


def _normalize_needfix_task_plan(
    needfix_id: str, task_plan: Any
) -> tuple[Any, list[dict[str, str]], dict[str, str]]:
    """Return ``(plan, plan_normalizations, filled_from)`` for a conversion plan.

    Shape coercions are owned by ``needfix_store.coerce_task_plan_shape``. An
    omitted ``runner`` is filled from the workforce_rank top-1 launch contract
    (``workforce_rank:top1``), or, when that ranking rests on the conservative
    prior only, from the best candidate above the cheapest cost tier
    (``workforce_rank:prior_only_mid_tier``). An explicit runner is never
    touched. A runner the ranking cannot name stays missing, so validation
    still refuses. A ranking never names a topic: an omitted ``topic`` is left
    to ``needfix_store``, which derives it from the NeedFix scope or title and
    lists it under ``derived_fields`` (NF-2026-02817).
    """

    plan, normalizations = needfix_store.coerce_task_plan_shape(task_plan)
    filled_from: dict[str, str] = {}
    if not isinstance(plan, dict) or "runner" in plan:
        return plan, normalizations, filled_from
    contract = _needfix_rank_launch_contract(needfix_id, plan)
    value = contract.get("runner")
    if isinstance(value, str) and value.strip():
        source = contract.get(_NEEDFIX_CONTRACT_FILL_SOURCE_KEY) or _NEEDFIX_FILL_SOURCE_RANK
        plan["runner"] = value
        filled_from["runner"] = source
        normalizations.append({"field": "runner", "normalization": "filled", "filled_from": source})
    return plan, normalizations, filled_from


# NF-2026-01447: with the contract suppressed, the bootstrap reply was measured
# at up to 11 KB, most of it these two diagnostic bodies.
_BOOTSTRAP_DIAGNOSTIC_KEYS = ("last", "reconciler", "details", "tasks", "rows")


def _bootstrap_diagnostics_folded(value: Any) -> Any:
    """Drop one bootstrap block's diagnostic bodies, keeping its own facts."""

    if not isinstance(value, Mapping):
        return value
    omitted = [key for key in _BOOTSTRAP_DIAGNOSTIC_KEYS if key in value]
    if not omitted:
        return value
    folded = {
        key: item
        for key, item in value.items()
        if key not in _BOOTSTRAP_DIAGNOSTIC_KEYS
    }
    size, digest = core._evidence_identity(dict(value))
    folded["diagnostics_omitted"] = omitted
    folded["diagnostics_bytes"] = size
    folded["diagnostics_sha256"] = digest
    return folded


def _without_argv_echo(result: dict[str, Any]) -> dict[str, Any]:
    """Drop ``command`` from an envelope: for reject_review its argv carries
    the manager's own reason verbatim (13.8% of the reply, 89% of it reason)."""

    stripped = dict(result)
    stripped.pop("command", None)
    return stripped


def _include_card_refusal(include_card: str) -> dict[str, Any] | None:
    """Refuse an out-of-vocabulary ``include_card`` BEFORE the mutation runs.

    ``include_card`` only decides how much of the post-transition card the
    reply renders; it is never a reason to perform a write and then answer
    ``ok: False``. Checking it after the call would report a refusal for a
    transition that actually landed and discard its receipt, so every
    lifecycle wrapper calls this first and the projection re-checks only as
    defense in depth. The MCP boundary already constrains the Literal; this
    covers direct Python callers and tests.
    """

    if include_card in _CARD_INCLUDE_MODES:
        return None
    return {
        "ok": False,
        "error": "invalid_include_card",
        "allowed": list(_CARD_INCLUDE_MODES),
        "received": str(include_card)[:40],
    }


def _detail_refusal(detail: str, modes: tuple[str, ...] = _STATUS_DETAIL_MODES) -> dict[str, Any] | None:
    """Refuse an out-of-vocabulary ``detail`` on the two read wrappers.

    Without this the wrappers fall through their ``== "summary"`` /
    ``== "full"`` branches and answer with the evidence-mode render while
    stamping ``detail`` with whatever the caller typed -- a reply that says it
    is one thing and is another. The MCP boundary constrains the Literal; this
    covers direct Python callers and tests.
    """

    if detail in modes:
        return None
    return {
        "ok": False,
        "error": "invalid_detail",
        "allowed": list(modes),
        "received": str(detail)[:40],
    }


def _reply_at_detail(reply: Any, detail: str, compactor: Any) -> Any:
    """NF-2026-01021: the MCP reply at ``detail``; only an ``ok`` reply is compacted.

    ``full`` returns ``reply`` itself, so its bytes are exactly the pre-change
    reply. A refusal or error is never compacted. A compactor that raises
    never fails the tool call: the full reply comes back with
    ``compact_error=<ExceptionName>``.
    """

    if detail == "full" or not isinstance(reply, dict) or reply.get("ok") is not True:
        return reply
    try:
        return compactor(reply)
    except Exception as exc:  # noqa: BLE001 -- fail closed to the full reply
        return {**reply, "compact_error": type(exc).__name__}


def _review_batch_at_detail(batch: Any, detail: str) -> Any:
    """Each ``request_ids`` member compacted exactly like a single call; envelope untouched."""

    if detail == "full" or not isinstance(batch, dict) or batch.get("ok") is not True:
        return batch
    packets = batch.get("packets")
    if not isinstance(packets, list):
        return batch
    return {
        **batch,
        "packets": [
            _reply_at_detail(packet, detail, manager_reply_compact.compact_review_packet)
            for packet in packets
        ],
    }


def _with_runtime_generation(result: Any) -> Any:
    """Stamp which runtime generation served a launch/finalize reply (NF-2026-02495).

    Same ``runtime_generation.status()`` shape bootstrap and repo_current carry:
    ``{serving, current, stale}``, so a receipt names the code that produced it
    after a runtime publish swaps generations. Only stamped when a published
    generation exists (non-empty ``serving`` or ``current``); a dev checkout or
    a non-dict reply is returned unchanged so pinned replies stay byte-identical.
    """

    if not isinstance(result, dict):
        return result
    status = runtime_generation.status()
    if status.get("serving") or status.get("current"):
        result.setdefault("runtime_generation", status)
    return result


def _lifecycle_receipt(
    result: Any,
    *,
    schema_id: str,
    task_id: str,
    include_card: str,
    extra: Mapping[str, Any] | None = None,
) -> Any:
    """Project a lifecycle envelope (``stdout`` = post-transition card) to a receipt.

    Every server-derived key the core call attached (reviewer_finalization,
    learning_commit_owed, rework_delta_recovery, workspace_retention,
    source_graph_refresh, dependency_autolaunch, ...) is carried through; the
    card is replaced by its sha256/bytes unless ``include_card`` asks for it;
    ``command`` is never echoed. A reply without a parseable card (an error,
    or a mocked core) is returned as-is minus the argv echo so nothing is lost.
    """

    refusal = _include_card_refusal(include_card)
    if refusal is not None:
        return refusal
    if not isinstance(result, dict):
        return result
    card = _envelope_card(result)
    if not result.get("ok") or card is None:
        return _without_argv_echo(result) if "command" in result else result
    receipt: dict[str, Any] = {
        "schema_id": schema_id,
        "ok": True,
        "task_id": task_id,
        "status": card.get("status"),
        "worker_status": card.get("worker_status"),
    }
    receipt.update(_card_identity(card))
    for key, value in result.items():
        if key not in _ENVELOPE_KEYS:
            receipt[key] = value
    if result.get("stderr"):
        receipt["stderr"] = result["stderr"]
    if extra:
        receipt.update(extra)
    view = _card_view(card, include_card)
    if view is not None:
        receipt["card"] = view
    receipt["include_card"] = include_card
    return receipt


def _latest_task_event_payload(task_id: str, event_name: str) -> dict[str, Any] | None:
    """Best-effort read of the newest ``event_name`` audit row for a task.

    The reject_review event is where core records ``prior_episode`` (the
    card itself loses it in ``begin_claim_episode``); a read failure here
    only leaves that field ``None`` -- it never fails the mutation reply.
    """

    try:
        rows = task_store.get_task_events(core.repo_root(), task_id, limit=5)
    except (task_store.TaskStoreError, OSError, ValueError, TypeError):
        return None
    for row in rows:
        if str(row.get("event") or "") != event_name:
            continue
        try:
            payload = json.loads(str(row.get("payload") or "{}"))
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None
    return None


def _reject_review_receipt_fields(
    card: Mapping[str, Any], *, task_id: str, reason: str, to: str
) -> dict[str, Any]:
    feedback = card.get("review_feedback") if isinstance(card.get("review_feedback"), dict) else {}
    rejection = (
        card.get("rejection_disposition")
        if isinstance(card.get("rejection_disposition"), dict) else {}
    )
    rework = card.get("rework_predecessor") if isinstance(card.get("rework_predecessor"), dict) else {}
    reason_bytes = str(reason or "").encode("utf-8")
    event = _latest_task_event_payload(task_id, "reject_review") or {}
    launch_event = (
        _latest_task_event_payload(task_id, "review_ready")
        or _latest_task_event_payload(task_id, "launch")
        or {}
    )
    # NF-2026-02073: a rejection pin is written by every reject for the episode
    # it judged, so when present it is authoritative for request, reason and
    # category.  Reading the previous episode's feedback, rework or event fields
    # instead names the wrong request, reason or category.  The event supplies a
    # category only when it names the pinned request: a terminal reject writes no
    # reject_review event of its own, so an earlier episode's event must not.
    episode_event = (
        event
        if not rejection
        or str(event.get("request_id") or "") == str(rejection.get("request_id") or "")
        else {}
    )
    return {
        "to": to,
        "reason_identity": (
            (rejection.get("reason_identity") if rejection else None)
            or feedback.get("reason_identity")
            or event.get("reason_identity")
            or {
                "bytes": len(reason_bytes),
                "sha256": hashlib.sha256(reason_bytes).hexdigest(),
            }
        ),
        "failure_category": (
            rejection.get("failure_category") or episode_event.get("terminal_disposition")
        ),
        "failure_category_source": (
            rejection.get("failure_category_source") or episode_event.get("failure_category_source")
        ),
        "request_id": (
            rejection.get("request_id")
            or feedback.get("predecessor_request_id")
            or rework.get("request_id")
            or event.get("request_id")
            or card.get("launch_request_id")
            or launch_event.get("request_id")
        ),
        "claim_epoch": (
            rejection["claim_epoch"] if "claim_epoch" in rejection
            else rework.get("claim_epoch")
        ),
        "prior_episode": (
            rejection["prior_episode"] if "prior_episode" in rejection
            else event.get("prior_episode")
        ),
        "predecessor_changed_paths_count": len(feedback.get("predecessor_changed_paths") or []),
        # NF-2026-02564: the predecessor-resolution outcome next to the count.
        # Feedback written before the outcome was recorded (or by a retired
        # card's reject) reports no reuse and no named error.
        "predecessor_workspace_reused": feedback.get("predecessor_workspace_reused") is True,
        "rework_delta_reuse_error": (
            feedback.get("rework_delta_reuse_error")
            if isinstance(feedback.get("rework_delta_reuse_error"), str)
            else None
        ),
        "residual_identities_count": len(feedback.get("residual_identities") or []),
    }


# NF-2026-01940: one deterministic task_id -> request_id resolution for the
# manager tools that used to demand a request id the caller did not hold.
# ``review`` prefers the card's current review request (the one core's
# reject_review defaults to), ``launch`` its latest launched request; each falls
# back to the other, then to the newest matching audit event.
_REQUEST_ID_PREFERENCES = ("review", "launch")
_MAX_ECHOED_ID_CHARS = 128


def _event_request_id(task_id: str, event_name: str) -> str:
    payload = _latest_task_event_payload(task_id, event_name) or {}
    return str(payload.get("request_id") or "").strip()


def _resolve_task_request_id(task_id: str, *, prefer: str) -> tuple[str, str]:
    """Return ``(request_id, request_id_source)`` for a card, or ``("", "unresolved")``."""

    if prefer not in _REQUEST_ID_PREFERENCES:
        raise ValueError(f"prefer must be one of {_REQUEST_ID_PREFERENCES}")
    task_id = str(task_id or "").strip()
    if not task_id:
        return "", "unresolved"
    try:
        card = task_store.get_task(core.repo_root(), task_id)
    except (task_store.TaskStoreError, OSError, ValueError, TypeError):
        card = None
    review = launch = ""
    if isinstance(card, Mapping):
        terminal = card.get("terminal_review")
        evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
        review = core._predecessor_request_id_from_evidence(evidence)
        launch = str(card.get("launch_request_id") or "").strip()
    review_steps = (
        ("card_current_review", lambda: review),
        ("task_event_review_ready", lambda: _event_request_id(task_id, "review_ready")),
    )
    launch_steps = (
        ("card_latest_launch", lambda: launch),
        ("task_event_launch", lambda: _event_request_id(task_id, "launch")),
    )
    steps = (*review_steps, *launch_steps) if prefer == "review" else (*launch_steps, *review_steps)
    for source, read in steps:
        value = read()
        if value:
            return value, source
    return "", "unresolved"


def _request_id_for_tool(
    request_id: str,
    task_id: str,
    *,
    prefer: str,
    tool: str,
    require_task_id: bool = False,
) -> tuple[str, str, dict[str, Any] | None]:
    """Resolve a tool's request id: the caller's, else the card's (named source)."""

    shown_task = str(task_id or "")[:_MAX_ECHOED_ID_CHARS]
    if require_task_id and not shown_task.strip():
        return "", "", {"ok": False, "tool": tool, "error": "task_id_required"}
    if request_id:
        full, prefix_refusal = server_ext5.resolve_request_id_prefix(request_id, tool)
        return full, "caller", prefix_refusal
    if not shown_task.strip():
        return "", "", {"ok": False, "tool": tool, "error": "request_id_or_task_id_required"}
    resolved, source = _resolve_task_request_id(task_id, prefer=prefer)
    if not resolved:
        return "", source, {
            "ok": False,
            "tool": tool,
            "task_id": shown_task,
            "request_id_source": source,
            "error": f"request_id_unresolved_for_task:{shown_task}",
        }
    return resolved, source, None


def _with_request_id_source(result: Any, request_id: str, source: str) -> Any:
    """Name where a task-resolved request id came from; caller ids pass through untouched."""

    if source == "caller" or not isinstance(result, dict):
        return result
    annotated = dict(result)
    annotated.setdefault("request_id", request_id)
    annotated["request_id_source"] = source
    return annotated


def _current_request_assertion_refusal(
    task_id: str, request_id: str, *, schema_id: str
) -> dict[str, Any] | None:
    """Refuse when an asserted request id is not the card's current review request."""

    full = str(request_id or "").strip()
    base: dict[str, Any] = {
        "schema_id": schema_id,
        "ok": False,
        "task_id": task_id,
        "request_id": full[:_MAX_ECHOED_ID_CHARS],
    }
    if not full:
        return {**base, "error": "request_id_empty: omit request_id to skip the identity check"}
    current, source = _resolve_task_request_id(task_id, prefer="review")
    if not current:
        return {**base, "error": "request_id_unverifiable", "request_id_source": source}
    if full != current:
        return {
            **base,
            "error": "request_id_mismatch",
            "current_request_id": current,
            "request_id_source": source,
        }
    return None


def _undeclared_needfix_refusal(title: str, objective: str) -> dict[str, Any] | None:
    """Refuse a card that names an active NeedFix in prose without a whole Resolves:/Refs: line.

    Unknown ids and terminal rows (resolved, rejected, duplicate, ...) never block.
    """

    active: list[str] = []
    for needfix_id in accept_commit.undeclared_needfix_ids(title, objective):
        try:
            row = needfix_store.get_needfix(core.repo_root(), needfix_id)
        except needfix_store.NeedFixNotFoundError:
            continue
        if row.get("status") not in needfix_store.NEEDFIX_TERMINAL_STATUSES:
            active.append(needfix_id)
    if not active:
        return None
    fix = (
        "add one whole line per row to the objective: 'Resolves: <id>' if this card fixes it, "
        "'Refs: <id>' if it only references it"
    )
    return {
        "ok": False,
        "error": "needfix_named_not_declared",
        "needfix_ids": active,
        "fix": fix,
        "returncode": 2,
        "command": [],
        "stdout": "",
        "stderr": f"needfix_named_not_declared: {', '.join(active)}; {fix}",
    }


def _task_create_receipt(
    created: Any,
    *,
    echo_card: bool,
    template_provenance: Mapping[str, Any] | None = None,
) -> Any:
    """Project ``core.create_task``'s envelope to a creation receipt.

    ``receipt_state``/``created``/``reconciled`` stay exactly as core set
    them, so a reconciled existing card is never mistaken for a fresh one.
    Errors are returned unchanged. ``echo_card=True`` returns today's full
    envelope (stdout = the persisted card) for callers that parse it.

    ``template_provenance`` is the provenance the template wrapper derived and
    handed to core. The persisted card is the authority whenever it can be
    read; this argument only supplies the same fact when the envelope carries
    no parseable card, so the receipt names it in exactly one place and no
    caller has to parse ``stdout`` to find it.
    """

    fallback_provenance = (
        dict(template_provenance) if isinstance(template_provenance, Mapping) else None
    )
    if echo_card or not isinstance(created, dict) or not created.get("ok"):
        return created
    card = _envelope_card(created)
    if card is None:
        # Nothing to project. Keep the envelope exactly as core built it and
        # add only the server-derived provenance, which lives nowhere else in
        # it -- dropping it would lose the one fact this tool alone produces.
        if fallback_provenance is None:
            return created
        return {**created, "template_provenance": fallback_provenance}
    project_context = card.get("project_context") if isinstance(card.get("project_context"), dict) else {}
    source_graph = (
        project_context.get("source_graph")
        if isinstance(project_context.get("source_graph"), dict) else {}
    )
    receipt: dict[str, Any] = {
        "schema_id": "aiworkhub.task_create_receipt.v1",
        "ok": True,
        "task_id": created.get("task_id") or card.get("task_id"),
        "created": created.get("created"),
        "reconciled": created.get("reconciled"),
        "receipt_state": created.get("receipt_state"),
        "status": card.get("status"),
        "worker_status": card.get("worker_status"),
        "runner": card.get("runner"),
        "topic": card.get("topic"),
        "scope_warnings": created.get("scope_warnings", []),
        "validation_roles": card.get("validation_roles"),
        "work_kind": card.get("work_kind"),
        "risk_tier": card.get("risk_tier"),
        "risk_tier_origin": card.get("risk_tier_origin"),
        "risk_signals": card.get("risk_signals"),
        "difficulty": card.get("difficulty"),
        "difficulty_origin": card.get("difficulty_origin"),
        "validation_exemption": card.get("validation_exemption"),
        "template_provenance": card.get("template_provenance") or fallback_provenance,
        "project_context": {"source_graph": {"query": source_graph.get("query")}},
    }
    receipt.update(_card_identity(card))
    for key, value in created.items():
        if key not in _ENVELOPE_KEYS and key not in receipt:
            receipt[key] = value
    return receipt


def _needfix_add_receipt(
    row: Any, *, before: str, kind_normalized: dict[str, str] | None
) -> Any:
    """Project a stored NeedFix row to an add receipt with an explicit
    dedupe outcome. A dedupe hit returns the pre-existing row, whose
    ``created_at`` precedes this call; a fresh insert's does not."""

    if not isinstance(row, dict):
        return row
    provenance = row.get("provenance") if isinstance(row.get("provenance"), dict) else {}
    created_at = str(row.get("created_at") or "")
    deduped = bool(created_at) and created_at < before
    return {
        "schema_id": "aiworkhub.needfix_add_receipt.v1",
        "ok": True,
        "id": row.get("id"),
        "dedupe_key": row.get("dedupe_key"),
        "status": row.get("status"),
        "kind": row.get("kind"),
        "severity": row.get("severity"),
        "readiness_score": row.get("readiness_score"),
        "created_at": created_at,
        "updated_at": row.get("updated_at"),
        "provenance": {
            "origin": provenance.get("origin"),
            "verified": provenance.get("verified"),
        },
        "deduped": deduped,
        "existing_id": row.get("id") if deduped else None,
        "dedupe_evidence": "created_at_precedes_call" if deduped else "created_in_call",
        "kind_normalized": kind_normalized,
    }


def _needfix_update_receipt(row: Any, *, kind_normalized: dict[str, str] | None) -> Any:
    if not isinstance(row, dict):
        return row
    update = row.get("update_receipt") if isinstance(row.get("update_receipt"), dict) else {}
    evidence = row.get("evidence") if isinstance(row.get("evidence"), dict) else {}
    return {
        "schema_id": "aiworkhub.needfix_update_receipt.v1",
        "ok": True,
        "id": row.get("id"),
        "status": row.get("status"),
        "fields_changed": list(update.get("fields_changed") or []),
        "updated_at": row.get("updated_at"),
        "evidence_keys_after": list(
            update.get("evidence_keys_after") or sorted(str(key) for key in evidence)
        ),
        "event_id": update.get("event_id"),
        "kind_normalized": kind_normalized,
    }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _archive_many(
    *,
    tool: str,
    task_id: str,
    task_ids: list[str] | None,
    status: str | None,
    topic: str | None,
    older_than_hours: float | None,
    task_id_prefix: str | None,
    dry_run: bool,
    archive_one: Any,
) -> dict[str, Any]:
    """Shared body of the two archive tools: explicit ids or a selector, a
    read-only preview, then per-item fail-soft receipts under the caller's
    own write gate. Processing cards are still refused by the backend."""

    ids: list[str] = []
    single = str(task_id or "").strip()
    if single:
        ids.append(single)
    for candidate in list(task_ids or []):
        text = str(candidate or "").strip()
        if text and text not in ids:
            ids.append(text)
    selector = {
        "status": str(status).strip() if status else None,
        "topic": str(topic).strip() if topic else None,
        "older_than_hours": float(older_than_hours) if older_than_hours is not None else None,
        "task_id_prefix": str(task_id_prefix).strip() if task_id_prefix else None,
    }
    selector_used = any(value not in (None, "") for value in selector.values())
    if ids and selector_used:
        return {"ok": False, "error": "archive_ids_and_selector_exclusive", "server_tool": tool}
    if not ids and not selector_used:
        return {
            "ok": False,
            "error": "archive_target_required",
            "hint": "pass task_id, task_ids, or a selector (status/topic/older_than_hours/task_id_prefix)",
            "server_tool": tool,
        }
    if len(ids) > task_engine.MAX_ARCHIVE_BATCH:
        return {
            "ok": False,
            "error": "archive_batch_too_large",
            "limit": task_engine.MAX_ARCHIVE_BATCH,
            "received": len(ids),
            "server_tool": tool,
        }
    invalid = [candidate for candidate in ids if not core._TASK_ID_RE.fullmatch(candidate)]
    if invalid:
        return {"ok": False, "error": "invalid_task_id", "invalid_task_ids": invalid[:20], "server_tool": tool}
    selection: dict[str, Any] | None = None
    if selector_used:
        selection = task_engine.select_archivable_tasks(core.repo_root(), **selector)
        ids = [str(entry["task_id"]) for entry in selection["selected"]]
    if dry_run:
        preview: dict[str, Any] = {
            "schema_id": "aiworkhub.task_archive_preview.v1",
            "ok": True,
            "dry_run": True,
            "would_archive": ids,
            "count": len(ids),
            "server_tool": tool,
        }
        if selection is not None:
            preview["selector"] = {key: value for key, value in selector.items() if value not in (None, "")}
            preview["selection"] = selection
        return preview
    receipts = [task_engine.archive_receipt(candidate, archive_one(candidate)) for candidate in ids]
    archived = sum(1 for receipt in receipts if receipt["ok"])
    reply: dict[str, Any] = {
        "schema_id": "aiworkhub.task_archive_receipt.v1",
        "ok": archived == len(receipts),
        "dry_run": False,
        "count": len(receipts),
        "archived_count": archived,
        "failed_count": len(receipts) - archived,
        "receipts": receipts,
        "server_tool": tool,
    }
    if selection is not None:
        reply["selector"] = {key: value for key, value in selector.items() if value not in (None, "")}
        reply["selection"] = {
            key: selection[key] for key in ("refused", "truncated", "scanned", "limit")
        }
    if len(receipts) == 1 and not selector_used:
        reply.update(receipts[0])
    return reply


RiskSignal = Literal[
    "public_api",
    "combined_change",
    "authority_boundary",
    "concurrency",
    "destructive_change",
    "schema_migration",
    "security_sensitive",
    "release",
]

_BOOTSTRAP_RULES_REASON_MAX_CHARS = 160
_BOOTSTRAP_RULES_HINT = (
    "This repository declares no development rules or quality checks that "
    "workers and reviewers would receive; see aiworkhub_manager_development_rules."
)
_BOOTSTRAP_QUALITY_DOC_RELPATH = "docs/QUALITY_CONTROL.md"


def _bootstrap_rules_hint(development_rules: Mapping[str, Any], quality_checks: Mapping[str, Any]) -> str | None:
    """Name only what is missing, reading the same fields the reply reports."""

    if development_rules.get("state") == "valid" and quality_checks.get("declared_check_count"):
        return None
    rule_count = development_rules.get("rule_count")
    if (
        development_rules.get("state") == "valid"
        and isinstance(rule_count, int)
        and not isinstance(rule_count, bool)
        and rule_count > 0
    ):
        noun = "development rule" if rule_count == 1 else "development rules"
        status = quality_checks.get("status")
        if status == "unverified":
            return (
                f"This repository declares {rule_count} {noun} but no quality checks; "
                f"declare them in {quality_evidence.CONFIG_RELATIVE_PATH} "
                f"(see {_BOOTSTRAP_QUALITY_DOC_RELPATH})."
            )
        # A malformed or unreadable quality config is not "no rules": name it.
        return (
            f"This repository declares {rule_count} {noun} but its quality checks in "
            f"{quality_evidence.CONFIG_RELATIVE_PATH} are {status or 'unknown'}; "
            f"fix them (see {_BOOTSTRAP_QUALITY_DOC_RELPATH})."
        )
    return _BOOTSTRAP_RULES_HINT


def _bootstrap_rules_reason(prefix: str, exc: BaseException) -> str:
    return f"{prefix}{type(exc).__name__}: {exc}"[:_BOOTSTRAP_RULES_REASON_MAX_CHARS]


_BOOTSTRAP_TOOLCHAIN_ROWS_MAX = 8


def _bootstrap_toolchain_registry_entry(repo_root: Path) -> dict[str, Any]:
    """Compact fold of :func:`toolchain_registry.registry_status` (NF-2026-02513)."""

    status = toolchain_registry.registry_status(repo_root)
    entry: dict[str, Any] = {key: status[key] for key in ("state", "path", "schema") if key in status}
    for key in ("reason", "hint"):
        if isinstance(status.get(key), str):
            entry[key] = status[key][:_BOOTSTRAP_RULES_REASON_MAX_CHARS]
    rows = status.get("toolchains")
    if isinstance(rows, list):
        entry["toolchain_count"] = len(rows)
        entry["toolchains"] = [
            {
                "name": str(row.get("name") or "")[:64],
                "reachable": row.get("reachable") is True,
                "reason": str(row.get("reason") or "")[:_BOOTSTRAP_RULES_REASON_MAX_CHARS],
            }
            for row in rows[:_BOOTSTRAP_TOOLCHAIN_ROWS_MAX]
            if isinstance(row, Mapping)
        ]
        if len(rows) > _BOOTSTRAP_TOOLCHAIN_ROWS_MAX:
            entry["toolchains_truncated"] = True
    return entry


def _bootstrap_development_rules_entry(repo_root: Any) -> dict[str, Any]:
    """Fold the development rules report to state, count, digest or reason."""

    report = _development_rules_report(repo_root, False)
    state = report.get("state") if isinstance(report, Mapping) else None
    if state == "absent":
        return {"state": "absent"}
    if state == "valid":
        return {
            "state": "valid",
            "rule_count": report.get("rule_count"),
            "digest": report.get("manifest_digest"),
        }
    if state == "invalid":
        return {
            "state": "invalid",
            "reason": str(report.get("reason") or "")[:_BOOTSTRAP_RULES_REASON_MAX_CHARS],
        }
    return {"state": "unknown", "reason": "development_rules_state_unrecognised"}


def _bootstrap_repository_rules() -> dict[str, Any]:
    """Compact first-contact statement of the repository's declared rules; never raises."""

    try:
        repo_root = core.repo_root()
    except Exception as exc:
        reason = _bootstrap_rules_reason("repo_root_unavailable: ", exc)
        development_rules = {"state": "unknown", "reason": reason}
        quality_checks = {"status": "unknown", "reason": reason}
        return {
            "development_rules": development_rules,
            "quality_checks": quality_checks,
            "toolchain_registry": {"state": "unknown", "reason": reason},
            "hint": _bootstrap_rules_hint(development_rules, quality_checks),
        }
    try:
        development_rules = _bootstrap_development_rules_entry(repo_root)
    except Exception as exc:
        development_rules = {
            "state": "unknown",
            "reason": _bootstrap_rules_reason("", exc),
        }
    try:
        quality_checks = dict(quality_evidence.repo_config_status(repo_root))
    except quality_evidence.MalformedConfigError as exc:
        quality_checks = {
            "status": "invalid",
            "reason": str(exc)[:_BOOTSTRAP_RULES_REASON_MAX_CHARS],
        }
    except Exception as exc:
        quality_checks = {"status": "unknown", "reason": _bootstrap_rules_reason("", exc)}
    if isinstance(quality_checks.get("reason"), str):
        quality_checks["reason"] = quality_checks["reason"][:_BOOTSTRAP_RULES_REASON_MAX_CHARS]
    try:
        toolchains = _bootstrap_toolchain_registry_entry(repo_root)
    except Exception as exc:
        toolchains = {"state": "unknown", "reason": _bootstrap_rules_reason("", exc)}
    block: dict[str, Any] = {
        "development_rules": development_rules,
        "quality_checks": quality_checks,
        "toolchain_registry": toolchains,
    }
    hint = _bootstrap_rules_hint(development_rules, quality_checks)
    if hint:
        block["hint"] = hint
    return block


@mcp.tool()
def aiworkhub_manager_bootstrap(
    include_contract: bool = False,
    known_contract_sha256: str = "",
    include_diagnostics: bool = False,
) -> dict[str, Any]:
    """CALL FIRST: mandatory repository manager contract and callback workflow.

    The identity block -- role, verified route, repository and storage
    readiness, task health, the last hygiene pass and the Claude-route
    dispatcher state -- is on every reply, so repository_current and
    ``aiworkhub_task_health`` need no call of their own.  The contract prose is delivered
    once per verified session and then suppressed with its sha; pass
    include_contract=true to re-read it, or known_contract_sha256 to prove you
    already hold it.

    A reply that suppresses the contract (``contract_delivered=false``) is the
    steady-state one, and it was measured at up to 11 KB -- most of it the last
    hygiene pass's per-task detail and the reconciler's own internals, which no
    caller gates on (NF-2026-01447). Those bodies are dropped from
    ``task_hygiene``/``task_health`` and replaced by the names omitted plus the
    block's sha256/bytes, so nothing silently disappears; the verdicts and
    counts beside them stay exact. ``include_diagnostics=true`` keeps them.

    Args:
        include_contract: true re-delivers the full contract prose even when it was already delivered this session; default false.
        known_contract_sha256: contract_sha256 from an earlier reply, proving you already hold that contract so its prose stays suppressed; omit if you do not hold it.
        include_diagnostics: true keeps the full task_hygiene and task_health diagnostic bodies on a reply that suppresses the contract; default false folds them to the omitted names plus sha256 and bytes.
    """

    reply = core.manager_bootstrap(
        include_contract=bool(include_contract),
        known_contract_sha256=str(known_contract_sha256 or ""),
        bootstrap_call=True,
    )
    if not isinstance(reply, dict):
        return reply
    reply = _with_recovered_accept_jobs(reply)
    # Built here, never in core.manager_bootstrap: that function is the route
    # gate behind most manager tools and must stay free of extra file reads.
    repository_rules = _bootstrap_repository_rules()
    tool_profile = _bootstrap_tool_profile()
    exchange_inbox = _bootstrap_exchange_inbox()
    if bool(include_diagnostics) or reply.get("contract_delivered"):
        full_reply = dict(reply)
        full_reply["repository_rules"] = repository_rules
        full_reply["tool_profile"] = tool_profile
        if exchange_inbox is not None:
            full_reply["exchange_inbox"] = exchange_inbox
        return _with_bootstrap_provider_quota(full_reply)
    compact = dict(reply)
    if "task_hygiene" in compact:
        compact["task_hygiene"] = _bootstrap_diagnostics_folded(compact["task_hygiene"])
    if "task_health" in compact:
        compact["task_health"] = _bootstrap_diagnostics_folded(compact["task_health"])
    compact["include_diagnostics"] = False
    compact["diagnostics_request"] = {
        "tool": "aiworkhub_manager_bootstrap",
        "include_diagnostics": True,
    }
    compact["repository_rules"] = repository_rules
    compact["tool_profile"] = tool_profile
    if exchange_inbox is not None:
        compact["exchange_inbox"] = exchange_inbox
    return _with_bootstrap_provider_quota(compact)


def _bootstrap_tool_profile() -> dict[str, Any]:
    """NF-2026-02521: the active MCP profile, how many registered tools it lists, and the router."""
    surface = mcp_surface()
    return {
        "active": surface,
        "listed_count": sum(1 for name in tuple(_MCP_TOOL_FUNCTIONS) if mcp_tool_listed(name, surface)),
        "router": _tool_metadata.MANAGER_ROUTER_TOOL,
    }


def _bootstrap_exchange_inbox() -> dict[str, Any] | None:
    """NF-2026-02939: the unhandled Exchange problems for the first-contact reply, else None.

    None means Exchange is off or nothing is waiting, and then the reply carries no
    ``exchange_inbox`` key at all. Never raises: any failure reads as nothing waiting.
    NF-2026-02961: the repository is the verified manager route's, resolved by
    ``_manager_write_root`` like the exchange tools (a read, so ``writing=False``), never
    the ambient ``core.repo_root()``; an unverified route reads as nothing waiting.
    """

    try:
        from . import exchange_client

        root, refusal = _manager_write_root("exchange_write_off_seat", writing=False)
        if refusal is not None or root is None:
            return None
        return exchange_client.inbox_summary(root)
    except Exception:
        return None


# NF-2026-02521: stable refusal reasons of aiworkhub_manager_call; every one is
# decided before the target runs, so a refused call has no side effect.
MANAGER_CALL_REFUSAL_REASONS = (
    "tool_not_string",
    "router_recursion",
    "write_gate_closed",
    "not_manager_callable",
    "unknown_tool",
    "arguments_not_object",
    "unexpected_arguments",
    "missing_required_arguments",
)


def _manager_call_refusal(reason: str, tool: Any, detail: str) -> dict[str, Any]:
    if reason not in MANAGER_CALL_REFUSAL_REASONS:
        raise ValueError(f"unregistered manager_call refusal reason {reason!r}")
    return {
        "ok": False,
        "error": "manager_call_refused",
        "reason": reason,
        "tool": tool[:128] if isinstance(tool, str) else None,
        "detail": detail,
    }


def manager_call_dispatch(tool: Any, arguments: Any = None) -> Any:
    """Forward one call to a tool the manager profile can call, through the shared call gate.

    The gate is the stdlib tools/call one: the manager profile's
    ``mcp_tool_callable`` (manager, never the active surface, so manager_lean
    reaches exactly what manager reaches), then ``resolve_tool_arguments`` and
    ``missing_required_refusal`` against the target's own signature, then
    ``function(**arguments)``. The target's reply is returned unchanged, so a
    routed call and a direct call answer byte for byte alike; a target's
    exception propagates to the transport exactly as on a direct call.
    """
    router = _tool_metadata.MANAGER_ROUTER_TOOL
    if not isinstance(tool, str):
        return _manager_call_refusal(
            "tool_not_string", tool, mcp_unknown_tool_message(tool, _MCP_TOOL_FUNCTIONS, MCP_SURFACE_MANAGER)
        )
    if tool == router:
        return _manager_call_refusal("router_recursion", tool, f"{router} cannot route to itself")
    if tool in _WRITE_GATE_SKIPPED:
        return _manager_call_refusal(
            "write_gate_closed", tool, mcp_unknown_tool_message(tool, _MCP_TOOL_FUNCTIONS, MCP_SURFACE_MANAGER)
        )
    if not mcp_tool_callable(tool, MCP_SURFACE_MANAGER):
        return _manager_call_refusal(
            "not_manager_callable", tool, mcp_unknown_tool_message(tool, _MCP_TOOL_FUNCTIONS, MCP_SURFACE_MANAGER)
        )
    function = _MCP_TOOL_FUNCTIONS.get(tool)
    if function is None:
        return _manager_call_refusal(
            "unknown_tool", tool, mcp_unknown_tool_message(tool, _MCP_TOOL_FUNCTIONS, MCP_SURFACE_MANAGER)
        )
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return _manager_call_refusal(
            "arguments_not_object", tool, f"arguments must be an object, got {type(arguments).__name__}"
        )
    resolved, problem = resolve_tool_arguments(function, arguments)
    if problem:
        return _manager_call_refusal("unexpected_arguments", tool, problem)
    missing = missing_required_refusal(function, resolved, arguments)
    if missing:
        return _manager_call_refusal("missing_required_arguments", tool, missing)
    return function(**resolved)


@mcp.tool(report_progress=True)
def aiworkhub_manager_call(tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Call any tool the manager profile can call, by its exact name, with its own arguments.

    Use it when the tool you need is callable on this server but absent from
    tools/list: every callable-only manager tool is reachable through it. The reply
    is the named tool's own reply, unchanged. Refused, with ok=false, a stable
    reason and nothing run: a name that is not a string, unknown, worker-only,
    dashboard-only or switched off because writes are disabled; this router's
    own name; arguments that are not an object, that the tool does not accept, or
    that omit one it requires.

    Args:
        tool: Exact registered name of the tool to call, as written in its own description.
        arguments: Object of that tool's own parameters by name; omit or pass an empty object when it needs none.
    """

    return manager_call_dispatch(tool, arguments)


def _with_recovered_accept_jobs(reply: dict[str, Any]) -> dict[str, Any]:
    """NF-2026-02831: restart the accept jobs a server kill orphaned; report them.

    Only a verified manager route with the write gate open restarts anything,
    because the restarted accept is gated on both. A failure is reported under
    ``accept_jobs_recovered.error`` and never fails bootstrap.
    """

    if reply.get("ok") is not True or reply.get("manager_verified") is not True:
        return reply
    report: dict[str, Any] = {"restarted": [], "skipped": []}
    try:
        if core.writes_allowed():
            from . import accept_job

            report = accept_job.recover_orphaned_jobs(
                core.repo_root(),
                manager=process_launcher.default_manager,
                restart=_restart_stored_accept,
            )
        else:
            report["reason"] = "write_gate_closed"
    except Exception as exc:  # noqa: BLE001 -- recovery never fails bootstrap
        report["error"] = f"accept_job_recovery_failed:{type(exc).__name__}"
    return {**reply, "accept_jobs_recovered": report}


def _with_bootstrap_provider_quota(reply: dict[str, Any]) -> dict[str, Any]:
    """NF-2026-02537: attach ``provider_quota`` only while a provider is parked or refused.

    Otherwise the bootstrap reply is byte-identical to the one without this
    hook.  A gauge (or repo-root) failure attaches nothing and never fails
    bootstrap; ``aiworkhub_manager_resource_status`` names that failure.
    """

    if reply.get("ok") is not True:
        return reply
    try:
        summary = hub_resource_queue.bootstrap_quota_summary(core.repo_root())
    except Exception:  # noqa: BLE001 -- a gauge failure never fails bootstrap
        return reply
    if summary is not None:
        reply["provider_quota"] = summary
    return reply


@mcp.tool()
def aiworkhub_manager_semantic_edit_prepare(
    file_path: str,
    start_line: int,
    end_line: int,
    include_fragment: bool = False,
    expected_first_line: str | None = None,
    expected_last_line: str | None = None,
) -> dict[str, Any]:
    """MANAGER EDIT: bind one verified file range before changing it.

    Args:
        file_path: Repo-relative path of an existing UTF-8 file; absolute paths, parent-directory escapes, .git and .aiworkhub are refused.
        start_line: First line of the range to bind, 1-based and inclusive.
        end_line: Last line of the range to bind, 1-based and inclusive.
        include_fragment: true forces the range text into the reply even if an earlier prepare already delivered the same unchanged range; default false.
        expected_first_line: Exact text of the range's first line; a mismatch refuses the prepare and reports the real line. Omit to skip the check.
        expected_last_line: Exact text of the range's last line; a mismatch refuses the prepare and reports the real line. Omit to skip the check.
    """

    return manager_ai_tools.semantic_edit_prepare(
        file_path=file_path,
        start_line=start_line,
        end_line=end_line,
        include_fragment=include_fragment,
        expected_first_line=expected_first_line,
        expected_last_line=expected_last_line,
    )


@mcp.tool()
def aiworkhub_manager_semantic_edit_apply(
    target_id: str,
    new: str,
    idempotency_key: str,
    allow_escape_level_change: bool = False,
) -> dict[str, Any]:
    """MANAGER EDIT: replace exactly one prepared, hash-bound range.

    `new` replaces the WHOLE prepared range; re-emit every line you keep.
    allow_escape_level_change: true only for an intentional regex/escape fix.

    Args:
        target_id: Target id returned by aiworkhub_manager_semantic_edit_prepare for the range being replaced.
        new: Replacement text for the WHOLE prepared range; re-emit every line you keep.
        idempotency_key: Caller-chosen key; replaying the same key with the same content is a no-op.
        allow_escape_level_change: true only for an intentional regex/escape fix; otherwise a re-emitted line whose backslash level changed is refused.
    """

    return manager_ai_tools.semantic_edit_apply(
        target_id=target_id,
        new=new,
        idempotency_key=idempotency_key,
        allow_escape_level_change=allow_escape_level_change,
    )


@mcp.tool()
def aiworkhub_manager_source_graph_query(
    mode: worker_ai_tools_mcp.SourceGraphMode,
    query: str,
    budget: int = 64,
    target: str | None = None,
    cursor: str | None = None,
    continuation_cursor: str | None = None,
    bundle_type: worker_ai_tools_mcp.SourceGraphBundleType = "explore",
    workflow_stage: worker_ai_tools_mcp.WorkflowStage = "unspecified",
    request_id: str | None = None,
) -> dict[str, Any]:
    """MANAGER CODE DISCOVERY: use first and continuously before built-in file search; bodygrep is literal unless the query starts with re: (e.g. re:a|b).

    Args:
        mode: Lookup to run: focus, slice, context, file, lines (lean numbered read of one exact file target: query START-END, reply {ok, file_path, line_start, line_end, total_lines, source_hash, text}; no range reads the first 400 lines and sets capped), function, class, body, bodygrep, impact, trace, deps, bundle, diff (a registered worker worktree's changed files, symbols and paged hunks), or an analytic report (hotspots, churn, testmap, calls, ...).
        query: What to look up, non-blank, at most 512 bytes; its meaning depends on mode. In file or lines mode with an exact file target, a 1-based start-end line range returns exactly those lines. In bodygrep mode a query starting with re: (unquoted) is a per-line Python regular expression (match_kind regex); a quoted "re:..." stays literal.
        budget: Size budget for the reply; default 64, clamped to 8-160.
        target: Optional scope, at most 256 bytes: an exact symbol (bare name or file.symbol) for slice, body and function modes, the worker request id for diff, otherwise a path prefix; omit for unscoped.
        cursor: Page token for analytic modes, bodygrep and diff only (at most 64 bytes, 4096 for bodygrep, 256 for diff): pass the previous next_cursor back unchanged; other modes refuse it.
        continuation_cursor: Signed token, at most 1024 bytes, from a previous page of the same query whose response exceeded the output cap; not a bodygrep cursor.
        bundle_type: Used only by bundle mode: bugfix, feature, refactor, audit, optimize or explore (default).
        workflow_stage: Stage of the work this query supports: orientation, implementation, validation, review, rework or unspecified (default; the server infers the stage).
        request_id: Optional review_ready or validation_failed worker request id; queries then read that sealed candidate (authority_source=candidate_overlay) composed over canonical, read-only. An unknown, any other state, or drifted request returns ok=false, never canonical. Omit for canonical.
    """

    return manager_ai_tools.source_graph_query(
        mode=mode, query=query, budget=budget, target=target,
        cursor=cursor, continuation_cursor=continuation_cursor,
        bundle_type=bundle_type, workflow_stage=workflow_stage,
        request_id=request_id,
    )


@mcp.tool()
def aiworkhub_manager_session_current_state(
    topic: str = "management", limit: int = 12
) -> dict[str, Any]:
    """MANAGER READ: bounded canonical Session Manager current state.

    ``freshness.state`` judges only the topic's own returned rows: current, stale (with
    age and threshold in seconds) or unknown, which every fallback match reports.
    ``review_decisions`` lists this session's own newest decisions; ``session_id`` is
    the verified manager route's.

    Args:
        topic: Session topic to read, cut at 128 characters; default management. Falls back to the manager's own thread, then to documents that mention the topic.
        limit: Maximum session documents to return, newest first; default 12, clamped to 1-20.
    """

    return manager_ai_tools.session_current_state(topic=topic, limit=limit)


@mcp.tool()
def aiworkhub_manager_resource_status(resource: str = "") -> dict[str, Any]:
    """MANAGER READ: queue of a hub-managed resource such as cpu_heavy.

    Returns the holder, the waiters in the order they will be served, and each
    entry's priority and wait time, from the runtime database; ``host_slots``
    adds the host heavy-slot holders and queued waiters with their priority
    class (accept > rerun > finalization) and wait start. ``safe_to_reload``
    lists the accept jobs, workers, reviewers and host jobs a restart would
    kill now; ``safe`` is true only when all four are readable and empty.

    Args:
        resource: Hub resource name, e.g. cpu_heavy; empty returns every known resource.
    """

    from . import restart_recovery

    root = core.repo_root()
    reply = hub_resource_queue.status_reply(root, resource)
    reply["safe_to_reload"] = restart_recovery.safe_to_reload(root)
    return reply


def _manager_write_root(
    off_seat_error: str, *, writing: bool = True
) -> tuple[Path | None, dict[str, Any] | None]:
    """The gate a manager write that reaches past this hub shares (hub mail, exchange).

    A write is refused from a Manager Chat seat (``off_seat_error``), then while the
    write gate is closed; every call then needs the verified manager route
    (``_manager_loop_repo_root``), and the repository returned is that route's, never
    the ambient ``core.repo_root()``.
    """

    if writing and core._manager_chat_seat_identity() is not None:
        return None, {"ok": False, "error": off_seat_error}
    if writing and not core.writes_allowed():
        return None, {"ok": False, "error": "write_gate_closed", "surface": "manager_mcp"}
    return _manager_loop_repo_root()


@mcp.tool()
def aiworkhub_manager_exchange_push(report: dict[str, Any]) -> dict[str, Any]:
    """MANAGER WRITE: send one problem report to the LAN exchange server (NF-2026-02841).

    Use it when a problem this hub hit should reach the other hubs: reports with the
    same tool, kind and conditions merge into one ranked problem there. Sends the
    report with this hub's random hub_id, its signature (sha256 of tool, kind and
    conditions) and the package version, after one hello per process. The body and the
    hello are scanned with the private-names deny list first: a hit sends nothing and
    returns private_name_refused. The address and token come from the git-ignored
    .aiworkhub/runtime/exchange/client.json the VS Code extension keeps in step; a
    missing file or an empty url means the exchange is off: exchange_disabled, nothing
    sent, no connection opened. Needs the open write gate and the verified manager
    route, whose repository it uses; refused from a Manager Chat seat
    (exchange_write_off_seat). Replies {ok, problem_id, merged}, never the token.

    Args:
        report: title, tool, kind and severity strings; conditions as an object of scalar values that are not paths; measured {occurrences, window_seconds, lost_seconds, lost_tokens} or unmeasured true (the default); optional opinion and related_signatures.
    """

    root, refusal = _manager_write_root("exchange_write_off_seat")
    if refusal is not None:
        return refusal
    from . import exchange_client

    return exchange_client.push_report(root, report)


@mcp.tool()
def aiworkhub_manager_exchange_pull(status: str = "new") -> dict[str, Any]:
    """MANAGER WRITE: pull the LAN exchange server's problems into this hub's inbox.

    Use it when you want the problems other hubs reported. Sends one GET
    /api/v1/problems and writes each problem to the git-ignored
    .aiworkhub/runtime/exchange/inbox/<casefolded problem_id>.json. Every row is
    validated and encoded before any is written: a bad id, an unencodable row or ids
    equal once casefolded are skipped and counted as rejected, per reason. An unchanged
    row is not rewritten, and a problem naming a private-names entry is kept with
    private_name_hit true instead of being dropped. A missing client.json or an empty url
    means the exchange is off: exchange_disabled, no connection opened. Needs the open
    write gate and the verified manager route, whose repository it uses; refused from a
    Manager Chat seat (exchange_write_off_seat). Replies counts only: {ok, pulled, new,
    flagged, rejected, rejected_reasons, truncated, inbox_dir}, truncated being the
    server's flag that its list was cut.

    Args:
        status: Problem status to pull: new (default), pulled, converted, rejected or fixed; empty pulls every status.
    """

    root, refusal = _manager_write_root("exchange_write_off_seat")
    if refusal is not None:
        return refusal
    from . import exchange_client

    return exchange_client.pull_problems(root, status)


@mcp.tool()
def aiworkhub_manager_exchange_confirm(problem_id: str, verdict: str) -> dict[str, Any]:
    """MANAGER WRITE: tell the LAN exchange server whether a fix worked on this hub.

    Use it after checking an exchange problem on this hub's current version. Sends one
    POST /api/v1/problems/<problem_id>/confirmations with this hub's hub_id, the package
    version and the verdict; the server keeps one verdict per problem, hub and version,
    and the latest wins. A missing client.json or an empty url means the exchange is
    off: exchange_disabled, no connection opened. Needs the open write gate and the
    verified manager route, whose repository it uses; refused from a Manager Chat seat
    (exchange_write_off_seat).

    Args:
        problem_id: Exchange problem id as pulled into the inbox: letters, digits, _ or -, at most 64 characters.
        verdict: confirmed_fixed, still_present or not_observed.
    """

    root, refusal = _manager_write_root("exchange_write_off_seat")
    if refusal is not None:
        return refusal
    from . import exchange_client

    return exchange_client.confirm_fix(root, problem_id, verdict)


@mcp.tool()
def aiworkhub_manager_candidate_tree(request_id: str) -> dict[str, Any]:
    """MANAGER READ: path and state of a request's full candidate tree.

    The tree is built by the host validation stage (host_commands/host_sweep)
    from canonical plus the candidate overlay; ready means the stage finished.
    When the host stage never ran (e.g. a validation_failed candidate) the reply
    is a read-only view of the retained worker worktree instead
    (source=retained_worktree, ready=false): its path, base_oid, changed paths and
    the first diff page; continue with Source Graph mode=diff target=<request_id>.
    Nothing retained is refused as candidate_tree_not_retained.

    Args:
        request_id: Id of the worker request whose candidate tree to report.
    """

    substatus = ""
    try:
        status = process_launcher.default_manager().status(request_id)
        if isinstance(status, Mapping):
            substatus = str(status.get("terminal_substatus") or "")
    except Exception:  # noqa: BLE001 - the substatus only decorates a refusal.
        substatus = ""
    return host_validation_stage.manager_candidate_tree_view(
        core.repo_root(), request_id, terminal_substatus=substatus
    )


@mcp.tool()
def aiworkhub_manager_correction_prepare(
    request_id: str,
    edits: list[dict[str, Any]],
    run_validation: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """MANAGER: build one hash-verified manager_correction patch on the sealed candidate.

    Each edit's range is read where accept reads it: the sealed worktree for a
    candidate-changed path, canonical otherwise. All edits compose into ONE
    unified diff, re-applied by accept's own applier before it is returned, so
    aiworkhub_agent_accept_review(manager_correction={patch: ...}) applies it
    byte-exactly.
    Reply: patch, patch_sha256, paths, created, deleted, paths_outside_candidate
    (each needs an allowed_writes_amendment). Overlapping edits, an out-of-bounds
    range or a mismatching anchor refuse by name and nothing is written.

    Args:
        request_id: Id of the worker request whose sealed candidate the patch corrects.
        edits: List of {path, start, end, replacement, expected_first_line?, expected_last_line?}; 1-based inclusive lines, replacement replaces the whole range ("" deletes it); start=end=0 on an absent path creates it.
        run_validation: Also apply the patch to an isolated copy and run the card's declared validation rows there; returns per-row passed/failed and output tails, then deletes the copy.
        confirm: Must be true with run_validation=true, which executes the card's validation commands on the host.
    """

    if run_validation and confirm is not True:
        return {"ok": False, "request_id": request_id, "error": "dry_run_requires_confirm"}
    from . import manager_correction_patch

    task_id = ""
    try:
        status = process_launcher.default_manager().status(request_id)
        if isinstance(status, Mapping):
            task_id = str(status.get("task_id") or "")
    except Exception:  # noqa: BLE001 - an unknown request refuses task_id_unknown below.
        task_id = ""
    return manager_correction_patch.prepare_manager_correction(
        core.repo_root(), request_id, edits, run_validation=run_validation, task_id=task_id
    )


_DEVELOPMENT_RULES_REPORT_SCHEMA = "aiworkhub.development_rules_report.v1"
_DEVELOPMENT_RULES_MANIFEST_RELPATH = ".aiworkhub/config/development_rules.json"
# Same bound the dashboard applies before parsing a repository manifest.
_DEVELOPMENT_RULES_MAX_BYTES = 2 * 1024 * 1024
_DEVELOPMENT_RULES_REASON_MAX_CHARS = 500
_DEVELOPMENT_RULES_ABSENT_NOTE = (
    "No development rules manifest: workers and reviewers receive no repository rules."
)


def _development_rules_example_manifest(rules: Any) -> dict[str, Any]:
    """Smallest manifest the parser accepts, built from the parser's own vocabulary."""

    return {
        "schema": rules.SCHEMA_ID,
        "schema_version": rules.SCHEMA_VERSION,
        "languages": ["python"],
        "rules": [
            {
                "id": "example_rule",
                "kind": rules.RuleKind.CODING_CONVENTION.value,
                "payload": {
                    "guideline_ids": ["example_guideline"],
                    "severity": rules.Severity.ERROR.value,
                },
            }
        ],
    }


def _development_rules_fold(value: Any, *, full: bool) -> Any:
    """Return ``value`` itself when full, else its ``{count, sha256}`` fold."""

    if full:
        return value
    import hashlib
    import json

    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return {"count": len(value), "sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest()}


def _development_rules_report(repo_root: Any, full: bool) -> dict[str, Any]:
    """Build the development rules report for one repository; never raises."""

    report: dict[str, Any] = {
        "ok": True,
        "schema_id": _DEVELOPMENT_RULES_REPORT_SCHEMA,
        "path": _DEVELOPMENT_RULES_MANIFEST_RELPATH,
    }

    def invalid(reason: str, code: str = "") -> dict[str, Any]:
        report["state"] = "invalid"
        report["reason"] = reason[:_DEVELOPMENT_RULES_REASON_MAX_CHARS]
        if code:
            report["reason_code"] = code
        return report

    try:
        from pathlib import Path

        from . import development_rules as rules

        root = Path(repo_root)
        path = root / _DEVELOPMENT_RULES_MANIFEST_RELPATH
        try:
            path.resolve().relative_to(root.resolve())
            with path.open("rb") as stream:
                data = stream.read(_DEVELOPMENT_RULES_MAX_BYTES + 1)
        except FileNotFoundError:
            if path.is_symlink():
                return invalid("development_rules_manifest_broken_symlink")
            report["state"] = "absent"
            report["message"] = _DEVELOPMENT_RULES_ABSENT_NOTE
            report["example_manifest"] = _development_rules_example_manifest(rules)
            return report
        except (OSError, RuntimeError, ValueError) as exc:
            return invalid(f"development_rules_manifest_unreadable: {type(exc).__name__}: {exc}")
        if len(data) > _DEVELOPMENT_RULES_MAX_BYTES:
            return invalid(
                f"development_rules_manifest_too_large: exceeds {_DEVELOPMENT_RULES_MAX_BYTES} bytes"
            )
        try:
            manifest = rules.parse_manifest_bytes(data)
        except rules.ManifestValidationError as exc:
            return invalid(str(exc), exc.reason.value)
        rule_rows = []
        for rule in manifest.rules:
            payload = rules._to_canonical(rule.payload)
            rule_rows.append(
                {
                    "id": rule.id,
                    "topic": rule.topic,
                    "kind": rule.kind.value,
                    "applicability": rules._to_canonical(rule.applicability),
                    "allow": _development_rules_fold(list(rule.allow), full=full),
                    "forbid": _development_rules_fold(list(rule.forbid), full=full),
                    "payload": _development_rules_fold(payload, full=full),
                }
            )
        manifest_digest = rules.canonical_digest(manifest)
        report["state"] = "valid"
        report["schema"] = manifest.schema
        report["schema_version"] = manifest.schema_version
        report["manifest_digest"] = manifest_digest
        report["rule_count"] = len(manifest.rules)
        report["full"] = bool(full)
        report["rules"] = rule_rows
        return report
    except Exception as exc:  # the tool reports a broken manifest; it never raises
        return invalid(f"development_rules_report_failed: {type(exc).__name__}: {exc}")


@mcp.tool()
def aiworkhub_manager_development_rules(full: bool = False) -> dict[str, Any]:
    """MANAGER READ: show, validate and explain this repository's development rules manifest.

    Reports whether .aiworkhub/config/development_rules.json is absent, valid or
    invalid (state), and never writes. A valid manifest lists each rule's id, topic,
    kind and applicability; an absent one returns a minimal example_manifest that the
    parser accepts; an invalid one returns the parser's bounded error.

    Args:
        full: When true, return each rule's allow, forbid and payload bodies in full; default false folds each to count and sha256.
    """

    try:
        repo_root = core.repo_root()
    except Exception as exc:
        return {
            "ok": True,
            "schema_id": _DEVELOPMENT_RULES_REPORT_SCHEMA,
            "path": _DEVELOPMENT_RULES_MANIFEST_RELPATH,
            "state": "invalid",
            "reason": f"repo_root_unavailable: {type(exc).__name__}: {exc}"[
                :_DEVELOPMENT_RULES_REASON_MAX_CHARS
            ],
        }
    return _development_rules_report(repo_root, bool(full))


@mcp.tool()
def aiworkhub_manager_worker_steer(request_id: str, message: str) -> dict[str, Any]:
    """MANAGER STEER: send a text correction to one running worker without restarting it.

    Use when a live attempt is on a wrong hypothesis and cancelling would waste its
    work; use aiworkhub_agent_cancel_task to stop it instead. The correction is appended
    to a durable, ordered history, reaches the worker on its next tool reply and is
    acknowledged by the worker per seq. It carries text only: the card,
    allowed_writes, forbidden, required_outputs, risk tier and launch contract are never
    read or written, and the request id, worktree and ledger stay the same. Typed
    refusals: manager_unverified, request_unknown, request_not_live, message_empty,
    message_too_long.

    Args:
        request_id: Id of the launched worker request to correct; it must be running right now.
        message: The correction text, non-blank, at most 2000 characters.
    """

    from aiworkhub import worker_steering

    context, manager = manager_ai_tools._manager_context()
    if context is None:
        return {
            "ok": False,
            "schema_id": worker_steering.STEER_RESULT_SCHEMA_ID,
            "error": worker_steering.REFUSAL_MANAGER_UNVERIFIED,
            "reason": str(manager.get("error") or "verified_manager_identity_required"),
        }
    return worker_steering.steer(
        context.authority_repo,
        request_id,
        message,
        manager=manager,
        status_fn=lambda rid: process_launcher.default_manager().status(rid),
    )


_MANAGER_MEMORY_SEARCH_MAX_BYTES = 8 * 1024


def _manager_ai_memory_search(query: str, limit: int, full: bool) -> dict[str, Any]:
    """Summary search through ``manager_ai_tools``; ``full`` fills each hit via exact get.

    The search keeps its FTS repair and journal sync in ``manager_ai_tools``;
    ``full`` only replaces each hit's summary-only shape with the exact
    memory ``ai_memory_get`` returns, then re-bounds the reply to the same cap.
    """

    result = manager_ai_tools.ai_memory_search(query=query, limit=limit)
    if not full or result.get("ok") is not True:
        return result
    try:
        payload = json.loads(result["content"])
        hits = payload["results"]
    except (KeyError, TypeError, ValueError):
        return result
    if not isinstance(hits, list):
        return result
    for hit in hits:
        got = manager_ai_tools.ai_memory_get(key=str(hit.get("key", "")))
        try:
            memory = json.loads(got["content"])["memory"] if got.get("ok") is True else None
        except (KeyError, TypeError, ValueError):
            memory = None
        if isinstance(memory, dict):
            hit.update(
                value=memory.get("value"), value_truncated=False,
                tags=memory.get("tags"), scope=memory.get("scope"),
            )
        else:
            hit["full_value_error"] = "ai_memory_get_unavailable"
    text, truncated, kept = worker_ai_tools_mcp.fit_result_rows(
        payload, _MANAGER_MEMORY_SEARCH_MAX_BYTES,
    )
    return {
        **result, "content": text, "truncated": bool(result.get("truncated")) or truncated,
        "hit_count": len(hits) if kept is None else kept,
        "bytes": len(text.encode("utf-8")),
    }


@mcp.tool()
def aiworkhub_manager_ai_memory_search(query: str, limit: int = 8, full: bool = False) -> dict[str, Any]:
    """MANAGER READ: bounded canonical AI Memory search.

    Args:
        query: Words to search active AI Memories for, non-blank, at most 512 bytes. Results are BM25-ranked over key+value after dropping stopwords; a hit must match at least min(3, ceil(q/3)) distinct query terms, so zero hits is a valid answer.
        limit: Maximum memories to return; default 8, clamped to 1-10.
        full: Default false: each hit is key, score, matched_terms, updated_at and a summary of at most 400 characters. True also returns the full value, tags and scope; aiworkhub_manager_ai_memory_get returns the full value for one key.
    """

    return _manager_ai_memory_search(query, limit, bool(full))


@mcp.tool()
def aiworkhub_manager_ai_memory_get(key: str) -> dict[str, Any]:
    """MANAGER READ: exact active canonical AI Memory lookup.

    Args:
        key: Exact AI Memory key, at most 256 bytes; returns the newest active memory stored under it.
    """

    return manager_ai_tools.ai_memory_get(key=key)


@mcp.tool()
def aiworkhub_manager_ai_memory_related(key: str) -> dict[str, Any]:
    """MANAGER READ: bounded related canonical AI Memory lookup.

    Args:
        key: Exact key of the AI Memory to find related memories for, non-blank, at most 256 bytes; returns up to 8 other active memories sharing a tag.
    """

    return manager_ai_tools.ai_memory_related(key=key)


@mcp.tool()
def aiworkhub_manager_ai_memory_review(limit: int = 20, stale_days: int = 90) -> dict[str, Any]:
    """MANAGER READ: bounded read-only report of AI Memory supersede candidates; it proposes only and never writes, supersedes or archives.

    Args:
        limit: Maximum supersede candidates to return; default 20, clamped to 1-50.
        stale_days: Active memories whose updated_at (or created_at) is older than this many days are reported as stale; default 90. Memories with no timestamp are only counted as unknown_age, never dated.
    """

    return manager_ai_tools.memory_review_report(limit=limit, stale_days=stale_days)


@mcp.tool()
def aiworkhub_manager_kb_search(query: str, limit: int = 8) -> dict[str, Any]:
    """MANAGER READ: bounded canonical KB search.

    Args:
        query: Words to search active KB entries for, non-blank, at most 512 bytes; any word may match and results are ranked by how many do.
        limit: Accepted for signature stability but ignored; a search always returns at most 8 entries.
    """

    return manager_ai_tools.kb_search(query=query, limit=limit)


@mcp.tool()
def aiworkhub_manager_kb_get(key: str) -> dict[str, Any]:
    """MANAGER READ: exact canonical KB entry lookup.

    Args:
        key: Exact KB entry key, non-blank, at most 256 bytes; only an active entry is returned.
    """

    return manager_ai_tools.kb_get(key=key)


@mcp.tool()
def aiworkhub_manager_kb_related(key: str) -> dict[str, Any]:
    """MANAGER READ: bounded canonical KB relation lookup.

    Args:
        key: Exact key of the KB entry to find related entries for, non-blank, at most 256 bytes; related means a shared tag or a recorded link.
    """

    return manager_ai_tools.kb_related(key=key)


@mcp.tool()
def aiworkhub_manager_context_graph_search(
    query: str,
    limit: int = 12,
    roles: list[str] | None = None,
    event_types: list[str] | None = None,
    exclude_event_types: list[str] | None = None,
    since: str = "",
    thread_id: str = "",
    cursor: str = "",
    full: bool = False,
) -> dict[str, Any]:
    """MANAGER READ: search exact transcript-backed Context Graph evidence.

    Returns an excerpt centred on the match per event. A reply at the 32 KiB cap has
    truncated=true: repeat the call with its next_cursor.

    Args:
        query: Words to find in recorded conversation events, non-blank, at most 2048 bytes; all terms (up to 12) must match, else the literal text is searched in content and source_ref and the reply says fallback=true.
        limit: Maximum matching events over all pages; default 12, clamped to 1-50.
        roles: Keep only these speaker roles: user, assistant, tool, system, manager or worker; default all.
        event_types: Keep only these recorded event types; default all.
        exclude_event_types: Drop these recorded event types; default none.
        since: Keep only events at or after this ISO 8601 time, compared to the millisecond (UTC when it has no offset); default empty for all.
        thread_id: Keep only this recorded thread; default empty for all.
        cursor: next_cursor of a truncated reply, sent with the same query and filters; default empty for the first page.
        full: True returns each event's whole content beside its excerpt; default false. A body over the cap comes in slices with content_complete=false.
    """

    return manager_ai_tools.context_graph_search(
        query=query, limit=limit, roles=roles, event_types=event_types,
        exclude_event_types=exclude_event_types, since=since, thread_id=thread_id,
        cursor=cursor, full=full,
    )


@mcp.tool()
def aiworkhub_manager_context_graph_range(
    thread_id: str,
    around_event_id: int,
    before: int = 5,
    after: int = 5,
    roles: list[str] | None = None,
    event_types: list[str] | None = None,
    exclude_event_types: list[str] | None = None,
    since: str = "",
    cursor: str = "",
    full: bool = False,
) -> dict[str, Any]:
    """MANAGER READ: retrieve an exact bounded transcript range around one event.

    Returns an excerpt per event; use before=0, after=0 to read one whole event. A reply
    at the 32 KiB cap has truncated=true: repeat the call with its next_cursor.

    Args:
        thread_id: Conversation thread the event belongs to: letters, digits and _ . : -, starting with a letter or digit, at most 256 characters.
        around_event_id: Positive integer id of the center event within thread_id.
        before: Events passing the filters to include before the center; default 5, clamped to 0-50.
        after: Events passing the filters to include after the center; default 5, clamped to 0-50.
        roles: Keep only these speaker roles: user, assistant, tool, system, manager or worker; default all.
        event_types: Keep only these recorded event types; default all.
        exclude_event_types: Drop these recorded event types; default none.
        since: Keep only events at or after this ISO 8601 time, compared to the millisecond (UTC when it has no offset); default empty for all.
        cursor: next_cursor of a truncated reply, sent with the same event and filters; default empty for the first page.
        full: True returns each event's whole content beside its excerpt; default false. A body over the cap comes in slices with content_complete=false.
    """

    return manager_ai_tools.context_graph_range(
        thread_id=thread_id, around_event_id=around_event_id, before=before, after=after,
        roles=roles, event_types=event_types, exclude_event_types=exclude_event_types,
        since=since, cursor=cursor, full=full,
    )


@mcp.tool()
def aiworkhub_manager_context_graph_related(
    node_id: str,
    limit: int = 20,
    roles: list[str] | None = None,
    event_types: list[str] | None = None,
    exclude_event_types: list[str] | None = None,
    since: str = "",
    thread_id: str = "",
    cursor: str = "",
) -> dict[str, Any]:
    """MANAGER READ: retrieve bounded deterministic relations for one graph node.

    Each relation carries its source event's id, thread and excerpt; use the range tool to
    read that event whole. A reply at the 32 KiB cap has truncated=true: repeat the call
    with its next_cursor.

    Args:
        node_id: Context Graph node id to list relations for, non-blank, at most 512 bytes.
        limit: Maximum relations over all pages, newest source event first; default 20, clamped to 1-50.
        roles: Keep only source events of these speaker roles: user, assistant, tool, system, manager or worker; default all.
        event_types: Keep only source events of these recorded types; default all.
        exclude_event_types: Drop source events of these recorded types; default none.
        since: Keep only source events at or after this ISO 8601 time, compared to the millisecond (UTC when it has no offset); default empty for all.
        thread_id: Keep only source events of this recorded thread; default empty for all.
        cursor: next_cursor of a truncated reply, sent with the same node and filters; default empty for the first page.
    """

    return manager_ai_tools.context_graph_related(
        node_id=node_id, limit=limit, roles=roles, event_types=event_types,
        exclude_event_types=exclude_event_types, since=since, thread_id=thread_id, cursor=cursor,
    )


@mcp.tool()
def aiworkhub_manager_context_graph_event_write(
    role: str,
    event_type: str,
    content: str,
    source_ref: str,
    idempotency_key: str,
    task_id: str = "",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """MANAGER WRITE: append one exact current-thread conversation event.

    Args:
        role: Speaker role: user, assistant, tool, system, manager or worker.
        event_type: Event kind label, 1-256 characters: letters, digits and _ . : -, starting with a letter or digit.
        content: Event text, at most 64 KiB; may be empty.
        source_ref: Where the event came from, non-blank, at most 2048 bytes.
        idempotency_key: 8-192 characters matching ^[A-Za-z0-9][A-Za-z0-9_.:-]{7,191}$; replaying a key returns the stored event instead of appending again.
        task_id: Task the event relates to, same character rule as event_type; default empty for none.
        metadata: JSON object with extra fields, at most 16 KiB once serialized; default none.
    """

    return manager_ai_tools.context_graph_event_write(
        role=role,
        event_type=event_type,
        content=content,
        source_ref=source_ref,
        idempotency_key=idempotency_key,
        task_id=task_id,
        metadata=metadata,
    )


@mcp.tool()
def aiworkhub_manager_topic_close(topic: str, outcome: str) -> dict[str, Any]:
    """MANAGER WRITE: mark an owner thread closed with one Context Graph event.

    Writes one ``topic_closed`` event for the current manager session; calling it
    again with the same topic writes nothing more. Refused, with nothing written,
    without a verified manager, with the write gate closed, or with the Context
    Graph disabled.

    Args:
        topic: Name of the closed thread; whitespace is normalized, the text is cut to 200 characters, and it must not be blank.
        outcome: How the thread ended; whitespace is normalized and the text is cut to 500 characters.
    """

    return manager_ai_tools.topic_close(topic=topic, outcome=outcome)


@mcp.tool()
def aiworkhub_manager_context_graph_rebuild() -> dict[str, Any]:
    """MANAGER WRITE: rebuild derived graph state from the immutable ledger."""

    return manager_ai_tools.context_graph_rebuild()


@mcp.tool()
def aiworkhub_manager_workforce_catalog(
    full: bool = False,
    include_disabled: bool = False,
) -> dict[str, Any]:
    """MANAGER READ: configured models joined to observed canonical outcomes.

    ``full=True`` returns the complete payload exactly as before: every worker
    field plus outcome history.  The default keeps every top-level key that is
    not the worker list verbatim (summary, revision, manager envelope, ...)
    and folds the per-worker list to one compact row per worker -- worker_id,
    adapter_id, model, enabled, ``launch_eligible`` (build_routing_catalog's
    launchability key) and the row's ``outcomes`` ``sample_count`` and
    ``accepted_rate`` (read only from ``worker["outcomes"]``, omitted when
    absent, never invented) -- beside ``detail_omitted`` (bytes/sha256 of the canonical
    JSON of the full worker list) and a ``detail_request`` naming the full
    call (NF-2026-01566).  The default also omits workers whose ``enabled``
    and ``launch_eligible`` are both falsy, reporting ``disabled_omitted_count``;
    ``include_disabled=True`` keeps them as compact rows (NF-2026-01830).
    An error result passes through untouched.

    Args:
        full: True returns every worker field plus outcome history; default False folds each worker to one compact row.
        include_disabled: True keeps workers whose enabled and launch_eligible are both falsy as compact rows; default False omits them.
    """

    result = manager_ai_tools.workforce_catalog_read()
    if full or not isinstance(result, dict) or not result.get("ok"):
        return result
    workers = result.get("workers")
    if not isinstance(workers, list):
        return result

    def _enabled(item: Any) -> bool:
        if not isinstance(item, dict):
            return True
        return bool(item.get("enabled")) or bool(item.get("launch_eligible"))

    kept_workers = workers if include_disabled else [item for item in workers if _enabled(item)]
    folded = {key: value for key, value in result.items() if key != "workers"}
    folded["workers"] = [
        _compact_workforce_worker(item) if isinstance(item, dict) else item
        for item in kept_workers
    ]
    folded["disabled_omitted_count"] = len(workers) - len(kept_workers)
    canonical = json.dumps(workers, sort_keys=True, separators=(",", ":"), default=str)
    folded["detail_omitted"] = _serialized_fingerprint(canonical)
    folded["detail_request"] = {
        "tool": "aiworkhub_manager_workforce_catalog",
        "full": True,
    }
    return folded


_COMPACT_WORKER_FIELDS = ("worker_id", "adapter_id", "model", "enabled", "launch_eligible")
_COMPACT_WORKER_OUTCOME_COUNTS = ("sample_count", "accepted_rate")


def _serialized_fingerprint(text: str) -> dict[str, Any]:
    """Size and digest of one exact serialized payload, UTF-8 bytes throughout."""
    payload = text.encode("utf-8")
    return {"bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}


def _compact_workforce_worker(worker: dict[str, Any]) -> dict[str, Any]:
    """One bounded worker row: identity, effective enablement, launchability, counts.

    Fields the row does not carry are omitted, never invented.
    """
    row: dict[str, Any] = {}
    for key in _COMPACT_WORKER_FIELDS:
        if key in worker:
            row[key] = worker[key]
    outcomes = worker.get("outcomes")
    if isinstance(outcomes, dict):
        for key in _COMPACT_WORKER_OUTCOME_COUNTS:
            if key in outcomes:
                row[key] = outcomes[key]
    return row


@mcp.tool()
def aiworkhub_manager_workforce_rank(
    task_id: str,
    kinds: list[str],
    risk: str = "medium",
    context_tokens: int = 0,
    tool_needs: list[str] | None = None,
    quality_floor: float = 0.0,
    detail: StatusDetail = "summary",
) -> dict[str, Any]:
    """MANAGER READ: explainable cheapest-capable routing from current evidence.

    A vscode_lm-family route whose task card is not loaded (unknown task id) is
    excluded with reason ``capability:capability_unknown:<lookup>``: the rank
    never offers an adapter it cannot prove serves the card.

    ``detail="summary"`` (default) keeps every top-level selection field
    (selected_*, economic_advisory, etc.) exact; the selected compatible
    candidate and the next two keep their full row, every other compatible
    candidate is reduced to worker_id/adapter_id/model/score; excluded
    candidates are reduced to a count per exclusion reason plus the first
    10 as worker_id/adapter_id/model. ``detail="evidence"`` behaves like
    ``"full"``: both return today's payload exactly.

    Args:
        task_id: Id of the task the ranking is for; must be non-blank.
        kinds: Work kinds the task needs, from mechanical, code, research, linguistic and review; at least one, and a worker must support every kind listed.
        risk: Task risk: low, medium (default), high or critical; workers whose max_risk is lower are excluded.
        context_tokens: Estimated context the task needs in tokens, default 0 for no requirement; workers with a smaller max_context_tokens are excluded.
        tool_needs: Tools or capabilities the task needs, default none; workers lacking one are excluded.
        quality_floor: Minimum quality from 0.0 to 1.0 (clamped), default 0.0; workers whose quality_ceiling is below it are excluded.
        detail: summary (default) shrinks non-selected candidates to short rows; evidence and full both return the complete payload.
    """

    refusal = _detail_refusal(detail)
    if refusal is not None:
        return refusal
    result = manager_ai_tools.workforce_rank(
        task_id=task_id,
        kinds=kinds,
        risk=risk,
        context_tokens=context_tokens,
        tool_needs=tool_needs,
        quality_floor=quality_floor,
    )
    if detail != "summary" or not isinstance(result, dict) or not isinstance(result.get("candidates"), list):
        return result
    folded = mcp_summary_folds.fold_workforce_rank_summary(result)
    folded["detail"] = detail
    folded["detail_request"] = {
        "full": {"tool": "aiworkhub_manager_workforce_rank", "task_id": task_id, "detail": "full"},
    }
    return folded


_TASK_CREATE_VALIDATE_ONLY: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "aiworkhub_task_create_validate_only", default=False
)


@mcp.tool()
def aiworkhub_task_create_plan(
    cards: list[dict[str, Any]],
    launch: bool = False,
    launch_adapter_id: str = "",
) -> dict[str, Any]:
    """MANAGER WRITE: create a whole plan of task cards in one call and optionally launch the ready ones.

    Every card is checked (the same checks as aiworkhub_task_create, nothing
    written) before any card is created; one failing card refuses the plan and
    nothing exists afterwards. Cards are then created in dependency order, a
    card after the sibling cards it depends on. Sending the same plan again is
    safe: cards that already exist come back as existing_identical. A create
    refused after others were created stops the plan and names created,
    failed and not_created; correct that card and send the plan again.

    Args:
        cards: 1 to 32 objects. Each takes exactly the fields of aiworkhub_task_create (except echo_card); an unknown field, a missing required field, a duplicate task_id, a self dependency or a dependency cycle among the cards refuses the whole call.
        launch: Also launch, through aiworkhub_agent_launch_task, each created card that depends on no other card of this plan; default false. Cards that wait on a sibling are listed under waiting and start through the existing dependency autolaunch. A launch refusal is reported for its card and never undoes a create.
        launch_adapter_id: Adapter passed through to each launch; omit to let aiworkhub_agent_launch_task derive it. Refused with launch_adapter_requires_launch unless launch is true.
    """
    from . import task_decomposition

    if launch_adapter_id and not launch:
        return {"ok": False, "error": "launch_adapter_requires_launch", "created": []}

    def validate(card: dict[str, Any]) -> Any:
        token = _TASK_CREATE_VALIDATE_ONLY.set(True)
        try:
            return aiworkhub_task_create(**card)
        finally:
            _TASK_CREATE_VALIDATE_ONLY.reset(token)

    adapter_kwargs = {"adapter_id": launch_adapter_id} if launch_adapter_id else {}
    allowed, required = task_decomposition.plan_fields(aiworkhub_task_create)
    return task_decomposition.run_plan(
        cards,
        allowed=allowed,
        required=required,
        validate=validate,
        create=lambda card: aiworkhub_task_create(**card),
        launch=(
            (lambda task_id: aiworkhub_agent_launch_task(task_id=task_id, **adapter_kwargs))
            if launch else None
        ),
    )


@mcp.tool()
def aiworkhub_manager_session_write(
    action: context_writes.SessionAction,
    topic: str,
    content: str,
    idempotency_key: str,
    provenance: str,
    document_id: int | None = None,
) -> dict[str, Any]:
    """MANAGER WRITE: append one audited canonical Session Manager event, or
    edit one existing event.

    Append actions: start, event, checkpoint, state, handoff, close (no
    document_id).  Edit actions: ``amend`` rewrites the
    content of one exact existing document (FTS rebuilt, audit row recorded,
    context-graph mirror rewritten); ``redact`` deletes that document, its
    FTS row and its graph mirror (audit keeps the fact of the redaction,
    never the content).  Both require ``document_id`` and leave the document
    count/id audit trail truthful.

    Args:
        action: start, event, checkpoint, state, handoff or close appends a new document; amend rewrites one existing document and redact deletes it.
        topic: Session topic the document belongs to, non-blank, at most 256 bytes.
        content: Document text, non-blank, at most 32 KiB; optional for redact.
        idempotency_key: 8-192 characters matching ^[A-Za-z0-9][A-Za-z0-9_.:-]{7,191}$; replaying a key returns the stored result instead of writing again.
        provenance: Non-blank provenance text recorded in the audit row, at most 2048 bytes.
        document_id: Positive id of the existing document to amend or redact; required for those two actions and refused for the append actions.
    """

    return manager_ai_tools.session_write(
        action=action, topic=topic, content=content,
        idempotency_key=idempotency_key, provenance=provenance,
        document_id=document_id,
    )


@mcp.tool()
def aiworkhub_manager_ai_memory_write(
    action: context_writes.MemoryAction,
    key: str,
    idempotency_key: str,
    provenance: str,
    value: str = "",
    tags: str = "",
    scope: str = "project",
) -> dict[str, Any]:
    """MANAGER WRITE: remember, update, supersede, or archive canonical memory.

    Args:
        action: remember adds a memory for a key with no active one, update changes the active one, supersede stores a new row and marks the old one superseded, archive retires it.
        key: Memory key, non-blank, at most 256 bytes; update, supersede and archive need an active memory under it.
        idempotency_key: 8-192 characters matching ^[A-Za-z0-9][A-Za-z0-9_.:-]{7,191}$; replaying a key returns the first result instead of writing again.
        provenance: Non-blank provenance text recorded in the audit row, at most 2048 bytes.
        value: Memory text, at most 32 KiB; required except for archive.
        tags: Tag string, at most 1024 bytes; default empty.
        scope: Memory scope, non-blank, at most 64 bytes; default project.
    """

    return manager_ai_tools.ai_memory_write(
        action=action, key=key, value=value, tags=tags, scope=scope,
        idempotency_key=idempotency_key, provenance=provenance,
    )


@mcp.tool()
def aiworkhub_manager_kb_write(
    action: context_writes.KbAction,
    key: str,
    idempotency_key: str,
    provenance: str,
    title: str = "",
    body: str = "",
    category: str = "",
    tags: str = "",
    source_refs: str = "",
    replacement_key: str = "",
) -> dict[str, Any]:
    """MANAGER WRITE: upsert, ingest, supersede, or archive canonical KB data.

    Args:
        action: upsert or ingest creates or updates the entry for key, supersede stores a new entry under replacement_key and marks the old one superseded, archive retires the entry.
        key: KB entry key, non-blank, at most 256 bytes.
        idempotency_key: 8-192 characters matching ^[A-Za-z0-9][A-Za-z0-9_.:-]{7,191}$; replaying a key returns the first result instead of writing again.
        provenance: Non-blank provenance text recorded in the audit row, at most 2048 bytes.
        title: Entry title, at most 1024 bytes; required except for archive.
        body: Entry text, at most 32 KiB; required except for archive.
        category: Category label, at most 128 bytes; default empty.
        tags: Tag string, at most 1024 bytes; default empty.
        source_refs: Source references for the entry, at most 2048 bytes; default empty.
        replacement_key: Key of the new entry that supersedes key, at most 256 bytes and not already in use; required for supersede.
    """

    return manager_ai_tools.kb_write(
        action=action, key=key, title=title, body=body, category=category,
        tags=tags, source_refs=source_refs, replacement_key=replacement_key,
        idempotency_key=idempotency_key, provenance=provenance,
    )


@mcp.tool()
def aiworkhub_manager_learning_commit(
    task_id: str,
    request_id: str,
    repo_area: str | None = None,
    outcome: str = "",
    evidence_ids: list[str] | None = None,
    idempotency_key: str = "",
    provenance: str = "",
    root_cause_candidate: str = "",
    invariant_candidate: str = "",
    lesson_candidate: str = "",
    edge_candidates: list[dict[str, str]] | None = None,
    promote_ai_memory: bool = False,
    promote_context_graph: bool = False,
    promote_kb: bool = False,
    extra_evidence_ids: list[str] | None = None,
) -> dict[str, Any]:
    """MANAGER WRITE: persist and project one verified Learning Commit.

    SHORT FORM -- the one to use: ``task_id``, ``request_id`` and the lesson.
    Everything mechanical is resolved server-side from the card's OWN decision
    event: ``outcome`` is read from the adjudication (never asserted),
    ``repo_area`` from the paths that decision was taken over, ``evidence_ids``
    from the sealed FIXED_AND_VERIFIED acceptance reference, and
    ``idempotency_key``/``provenance`` are the deterministic strings the
    ``learning_commit_owed`` payload in your accept/reject reply already carried.
    ``failure_category`` is always derived server-side from the card's structured
    terminal evidence and is never caller-suppliable. ``repo_area`` omitted is
    derived from the decision's paths; any explicitly supplied value is
    normalized and honored, while an empty or whitespace value is refused with
    ``learning_commit_repo_area_invalid:empty``.

    Add your own references with ``extra_evidence_ids``. An evidence id must
    carry an allowed scheme -- ``file:``, ``http:`` or ``https:``. A ``sha256:``
    receipt id is refused, and any refusal here returns
    ``allowed_evidence_id_schemes``.

    ``outcome`` is ``accepted``, ``rejected`` or ``inconclusive``; only the first
    two may promote, and each promotion needs what its store demands (a lesson
    for AI Memory, an invariant for KB, an edge plus an acceptance for Context
    Graph).

    LONG FORM (compatibility): supply repo_area, outcome, evidence_ids,
    idempotency_key and provenance yourself and nothing is resolved. The lesson
    text is always the caller's; nothing is written without this call.

    Args:
        task_id: Id of the card whose accepted or rejected decision this learning commit records.
        request_id: Id of the judged worker request, as carried by the learning_commit_owed payload of the accept/reject reply.
        repo_area: Repository-relative area the lesson concerns, at most 256 bytes with no absolute path, .., backslash or colon; omit to derive it from the decision's paths.
        outcome: accepted, rejected or inconclusive; omit to read it from the card's own adjudication. Only accepted and rejected may promote.
        evidence_ids: Evidence ids, each starting with file:, http: or https: (a sha256: receipt id is refused); omit to resolve them from the card's sealed acceptance reference.
        idempotency_key: 8-192 characters matching ^[A-Za-z0-9][A-Za-z0-9_.:-]{7,191}$; omit to use the deterministic key from the learning_commit_owed payload.
        provenance: Non-blank provenance text recorded with the commit, at most 2048 bytes; omit to use the deterministic string from the learning_commit_owed payload.
        root_cause_candidate: Candidate root cause to record with the commit; default empty.
        invariant_candidate: Candidate invariant to record with the commit; promote_kb needs it. Default empty.
        lesson_candidate: Lesson text to record with the commit; promote_ai_memory needs it. Default empty.
        edge_candidates: Context Graph edges to propose, each an object with string keys source, target (different, at most 256 each) and relation (at most 64); promote_context_graph needs one.
        promote_ai_memory: True also promotes the lesson to AI Memory; needs outcome accepted or rejected, a lesson_candidate and an evidence id. Default false.
        promote_context_graph: True also promotes edge_candidates to the Context Graph; needs outcome accepted and an evidence id. Default false.
        promote_kb: True also promotes the invariant to the KB; needs outcome accepted or rejected, an invariant_candidate and an evidence id. Default false.
        extra_evidence_ids: Further evidence ids merged into the resolved or supplied evidence_ids, with the same allowed schemes; default none.
    """

    resolution: dict[str, Any] = {}
    supplied = list(evidence_ids or [])
    repo_area_omitted = repo_area is None
    if repo_area_omitted:
        repo_area = ""
    else:
        try:
            repo_area = learning_commit_store.normalize_supplied_repo_area(repo_area)
        except learning_commit_store.LearningCommitStoreError as exc:
            return {
                "ok": False,
                "error": str(exc)[:240],
                "surface": "manager_mcp",
                "allowed_evidence_id_schemes": list(
                    learning_commit_store.ALLOWED_EVIDENCE_ID_SCHEMES
                ),
            }
    mechanical = (outcome, idempotency_key, provenance)
    if (
        repo_area_omitted
        or not all(str(value or "").strip() for value in mechanical)
        or not supplied
    ):
        try:
            resolution = learning_commit_store.resolve_short_form(
                core.repo_root(),
                task_id=task_id,
                request_id=request_id,
                repo_area=repo_area if not repo_area_omitted else None,
            )
        except learning_commit_store.LearningCommitStoreError as exc:
            return {
                "ok": False,
                "error": str(exc)[:240],
                "surface": "manager_mcp",
                "allowed_evidence_id_schemes": list(
                    learning_commit_store.ALLOWED_EVIDENCE_ID_SCHEMES
                ),
            }
        repo_area = repo_area or str(resolution["repo_area"])
        outcome = outcome or str(resolution["outcome"])
        idempotency_key = idempotency_key or str(resolution["idempotency_key"])
        provenance = provenance or str(resolution["provenance"])
        supplied = supplied or list(resolution["evidence_ids"])

    merged = list(dict.fromkeys([*supplied, *(extra_evidence_ids or [])]))
    result = manager_ai_tools.learning_commit(
        task_id=task_id,
        request_id=request_id,
        repo_area=repo_area,
        outcome=outcome,
        evidence_ids=merged,
        idempotency_key=idempotency_key,
        provenance=provenance,
        root_cause_candidate=root_cause_candidate,
        invariant_candidate=invariant_candidate,
        lesson_candidate=lesson_candidate,
        edge_candidates=edge_candidates,
        promote_ai_memory=promote_ai_memory,
        promote_context_graph=promote_context_graph,
        promote_kb=promote_kb,
    )
    if isinstance(result, dict) and result.get("ok") is not True:
        # A refusal must NAME what was allowed. 16 of 40 measured calls failed on
        # shape, and the commonest was a scheme the error never enumerated.
        result = {
            **result,
            "allowed_evidence_id_schemes": list(
                learning_commit_store.ALLOWED_EVIDENCE_ID_SCHEMES
            ),
            "resolved_fields": resolution,
        }
    return result


def _learning_closeout_refusal(
    *,
    lesson_candidate: str | None,
    promote_ai_memory: bool,
    no_new_lesson_reason: str | None,
) -> dict[str, Any] | None:
    """Refuse a contradictory inline learning close-out BEFORE the decision runs.

    A lesson and a no-new-lesson reason are opposite answers for one decision,
    and refusing after an accept/reject landed would answer ``ok: False`` for a
    state change that already happened. Blank text counts as not supplied.
    """

    lesson = str(lesson_candidate or "").strip()
    reason = str(no_new_lesson_reason or "").strip()
    if lesson and reason:
        return {"ok": False, "error": "learning_inline_conflict"}
    if reason and reason not in learning_commit_store.NO_NEW_LESSON_REASONS:
        return {
            "ok": False,
            "error": "learning_disposition_invalid:unknown_no_new_lesson_reason",
            "allowed": list(learning_commit_store.NO_NEW_LESSON_REASONS),
            "received": reason[:40],
        }
    if promote_ai_memory and not lesson:
        return {"ok": False, "error": "learning_commit_memory_promotion_requires_lesson"}
    return None


def _with_learning_closeout(
    receipt: Any,
    *,
    task_id: str,
    request_id: str | None = None,
    lesson_candidate: str | None,
    promote_ai_memory: bool,
    extra_evidence_ids: list[str] | None,
    no_new_lesson_reason: str | None,
    skip_unresolved: bool = False,
    default_clean_accept: bool = False,
) -> Any:
    """Close a LANDED accept/reject out with the learning the manager supplied.

    With neither ``lesson_candidate`` nor ``no_new_lesson_reason`` the receipt
    comes back untouched, with ONE exception: ``default_clean_accept`` (only the
    accept wrapper passes it) and a receipt whose own
    ``learning_clean_accept`` is true -- no manager correction, no reviewer
    finding of any severity among the verified reports, no rework predecessor --
    records the typed ``no_generalizable_cause`` disposition through the same
    ``learning_commit_store.record_disposition`` path, marked
    ``defaulted_clean_accept`` (``recorded_by`` prefix and ``provenance``), and
    returns it under ``learning_disposition``. Anything not clean, every reject
    and every explicit lesson or reason behave exactly as supplied; an explicit
    value always wins over the default. Otherwise the commit
    reply lands under ``learning_commit`` and the disposition reply under
    ``learning_disposition``. The decision has already happened, so a failure
    here is reported under its own key and never changes ``ok`` or drops
    ``learning_commit_owed``.

    With ``skip_unresolved`` (only the reject wrapper passes it) and no
    resolvable request id -- there was genuinely no launch for this task to
    close learning out against -- the key reports
    ``{"skipped": True, "reason": "no_launch_request_for_task"}`` instead of
    a failure; ``ok`` and ``learning_commit_owed`` are left exactly as they
    were. Accept keeps ``learning_closeout_request_id_unresolved``.
    """

    lesson = str(lesson_candidate or "").strip()
    reason = str(no_new_lesson_reason or "").strip()
    defaulted = False
    if (
        not (lesson or reason)
        and default_clean_accept
        and isinstance(receipt, dict)
        and receipt.get("ok") is True
        and receipt.get(process_launcher_accept_review.LEARNING_CLEAN_ACCEPT_KEY) is True
    ):
        reason = "no_generalizable_cause"
        defaulted = True
        if reason not in learning_commit_store.NO_NEW_LESSON_REASONS:  # fail closed
            return receipt
    if not isinstance(receipt, dict) or receipt.get("ok") is not True or not (lesson or reason):
        return receipt
    owed = receipt.get("learning_commit_owed")
    decided = str(
        (owed.get("request_id") if isinstance(owed, Mapping) else None)
        or receipt.get("request_id")
        or request_id
        or ""
    ).strip()
    key = "learning_commit" if lesson else "learning_disposition"
    if not decided:
        receipt[key] = (
            {"skipped": True, "reason": "no_launch_request_for_task"}
            if skip_unresolved
            else {"ok": False, "error": "learning_closeout_request_id_unresolved"}
        )
        return receipt
    def close_out() -> Any:
        if lesson:
            return aiworkhub_manager_learning_commit(
                task_id=task_id,
                request_id=decided,
                lesson_candidate=lesson_candidate,
                promote_ai_memory=promote_ai_memory,
                extra_evidence_ids=extra_evidence_ids,
            )
        # Same verified-manager identity and write gate as aiworkhub_manager_learning_commit.
        # A defaulted disposition marks itself in ``recorded_by`` (the store
        # has no provenance column) and in the reply.
        provenance = process_launcher_accept_review.LEARNING_DEFAULT_CLEAN_ACCEPT_PROVENANCE
        disposition_reply = manager_ai_tools._write_invoke(
            lambda repo, actor: learning_commit_store.record_disposition(
                repo,
                task_id=task_id,
                request_id=decided,
                disposition=learning_commit_store.DISPOSITION_NO_NEW_LESSON,
                reason=reason,
                recorded_by=(
                    f"{provenance}:{actor['actor_id']}" if defaulted else actor["actor_id"]
                ),
            ),
            topic="learning_disposition",
            task_id=task_id,
        )
        if defaulted and isinstance(disposition_reply, dict):
            disposition_reply = {**disposition_reply, "provenance": provenance}
        return disposition_reply

    try:
        # NF-2026-02848: a WriteLeaseTimeout is retried within core's bound;
        # anything else (and an exhausted bound) is reported below while
        # ``learning_commit_owed`` stays on the receipt.
        reply = core.retry_on_write_lease_timeout(close_out)
    except Exception as exc:  # noqa: BLE001 -- the decision already landed
        reply = {"ok": False, "error": f"learning_closeout_failed:{type(exc).__name__}"}
    receipt[key] = reply
    return receipt


@mcp.tool()
def aiworkhub_manager_needfix_markdown_preview(
    source_paths: list[str] | None = None,
    follow_links: bool = True,
) -> dict[str, Any]:
    """MANAGER READ: preview bounded captured NeedFix candidates from Markdown.

    Args:
        source_paths: Repository-relative Markdown files to read; omit to use the built-in default sources. The count must stay within the intake limit.
        follow_links: True (default) also reads Markdown files linked from the sources, within the intake's source limits; false reads only the sources.
    """

    return manager_ai_tools.needfix_markdown_preview(
        source_paths=source_paths,
        follow_links=follow_links,
    )


@mcp.tool()
def aiworkhub_manager_needfix_markdown_commit(
    preview_id: str,
    source_paths: list[str] | None = None,
    follow_links: bool = True,
) -> dict[str, Any]:
    """MANAGER WRITE: commit an exact Markdown preview as captured items only.

    Args:
        preview_id: preview_id returned by aiworkhub_manager_needfix_markdown_preview for the same source_paths and follow_links; any other value is refused as preview_identity_mismatch.
        source_paths: Repository-relative Markdown files, exactly as given to the preview; omit when the preview used the built-in default sources.
        follow_links: Whether Markdown files linked from the sources are read too; it must match the preview, default true.
    """

    return manager_ai_tools.needfix_markdown_commit(
        source_paths=source_paths,
        preview_id=preview_id,
        follow_links=follow_links,
    )


@mcp.tool()
def aiworkhub_manager_runtime_publish() -> dict[str, Any]:
    """MANAGER WRITE: publish canonical HEAD's src/aiworkhub as a new installed runtime generation.

    Use this when an accepted runtime fix must go live for the next launches
    before the release cut (NF-2026-02495 self-hosting fast path). Builds
    ``<globalStorage>/runtime/generations/<version>-<shortsha>-dev`` from the
    tracked HEAD tree (never the dirty worktree), smoke-imports it with the
    runtime's python, and only on success atomically repoints
    ``runtime/current.json`` (aiworkhub.stable_runtime.v1). New launches,
    finalizations and retries through the stable launcher pick it up; in-flight
    ones finish on their generation. Fails closed with a named error and an
    untouched current.json; a dev checkout is refused as
    ``runtime_publish_refused_dev_checkout``. Nothing is pruned. The release
    cut stays the publishing path: an extension restart re-materializes the
    packaged generation.
    """

    return manager_ai_tools._write_invoke(
        lambda repo, actor: runtime_publish.publish(repo),
        topic="runtime_publish",
    )


@mcp.tool()
def aiworkhub_manager_workforce_upsert(
    worker_id: str,
    adapter_id: str,
    model: str,
    provider: str,
    supports: list[str],
    tools: list[str] | None = None,
    enabled: bool = True,
    max_context_tokens: int = 0,
    max_risk: str = "medium",
    quality_ceiling: float = 1.0,
    manager_score_adjustment: float = 0.0,
) -> dict[str, Any]:
    """MANAGER WRITE: audited bounded upsert of one repository worker model.

    Args:
        worker_id: Id of the worker to create or update, ^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$; an existing id is updated in place, at most 64 workers exist.
        adapter_id: Adapter that runs the worker; it must be one that repository policy allows.
        model: Model name, ^[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,127}$.
        provider: Provider name in the same format as worker_id; stored lowercased.
        supports: Non-empty list of task kinds the worker can take: mechanical, code, research, linguistic, review.
        tools: Tool names the worker has, matched against a task's tool needs; default none.
        enabled: False keeps the worker in the catalog but disabled; default true.
        max_context_tokens: Largest context in tokens the worker can take, 0-10,000,000; tasks needing more exclude it; default 0.
        max_risk: Highest task risk tier the worker may take: low, medium, high or critical; default medium.
        quality_ceiling: Highest quality floor the worker can meet, a float in [0, 1]; tasks demanding more exclude it; default 1.0.
        manager_score_adjustment: Manager adjustment added to the worker's routing success score, in percentage points from -20 to 20; default 0.0.
    """

    return manager_ai_tools.workforce_upsert(worker={
        "worker_id": worker_id,
        "adapter_id": adapter_id,
        "model": model,
        "provider": provider,
        "supports": supports,
        "tools": tools or [],
        "enabled": enabled,
        "max_context_tokens": max_context_tokens,
        "max_risk": max_risk,
        "quality_ceiling": quality_ceiling,
        "manager_score_adjustment": manager_score_adjustment,
    })


@mcp.tool()
def aiworkhub_manager_context_import(
    component: context_importer.Component,
    operation: context_importer.Operation,
    source_path: str = "",
    idempotency_key: str = "",
    import_id: str = "",
    provenance: str = "",
    limit: int = 10_000,
) -> dict[str, Any]:
    """MANAGER: dry-run, apply or rollback one explicit repo-local legacy context store.

    Args:
        component: Legacy store to import: session (transcript documents), memory (AI memory) or kb (KB entries).
        operation: dry_run only plans the import, apply inserts only new rows, rollback removes only the rows the named import run created.
        source_path: Repository-relative path of an existing SQLite file; no absolute path, .., symlink or .aiworkhub hub path; required for dry_run and apply.
        idempotency_key: Required for apply, 8-192 characters matching ^[A-Za-z0-9][A-Za-z0-9_.:-]{7,191}$; replaying a key returns the stored report.
        import_id: Id of the import run to roll back, as returned by its apply, in the same format as idempotency_key; required for rollback.
        provenance: Non-blank provenance text recorded with the import, cut to 2048 characters; required for apply and rollback.
        limit: Maximum source rows allowed, default 10000, clamped to 1-100000; a source with more rows is refused.
    """

    return manager_ai_tools.context_import(
        component=component,
        operation=operation,
        source_path=source_path,
        idempotency_key=idempotency_key,
        import_id=import_id,
        provenance=provenance,
        limit=limit,
    )


@mcp.tool()
def aiworkhub_manager_context_write_intents(request_id: str) -> dict[str, Any]:
    """MANAGER READ: inspect authenticated worker context-write proposals.

    Args:
        request_id: Id of the worker request whose authenticated context-write proposals to list.
    """

    return process_launcher.default_manager().context_write_intents(request_id)


@mcp.tool()
def aiworkhub_manager_context_write_intent_dispose(
    request_id: str,
    intent_id: str,
    decision: Literal["accepted", "rejected"],
    reason: str,
) -> dict[str, Any]:
    """MANAGER WRITE: explicitly accept or reject one worker proposal.

    Args:
        request_id: Id of the worker request whose context-write proposal is being decided; its task must be in review state.
        intent_id: 64-character lowercase hex id of one proposal, as returned by aiworkhub_manager_context_write_intents.
        decision: accepted applies the proposed write, rejected does not; repeating the same decision is idempotent, the opposite one is refused.
        reason: Non-blank justification recorded with the decision, at most 2048 UTF-8 bytes.
    """

    return process_launcher.default_manager().dispose_context_write_intent(
        request_id, intent_id, decision=decision, reason=reason,
    )


@mcp.tool()
def aiworkhub_manager_skill_propose(
    identity: str = "",
    version: str = "",
    scope: str = "",
    task_family: str = "",
    path_or_symbol: str = "",
    risk: str = "",
    stage: str = "",
    triggers: list[str] | None = None,
    confidence: float = 0.0,
    applicability: list[str] | None = None,
    procedure_steps: list[str] | None = None,
    avoid_rules: list[str] | None = None,
    preferred_tools: list[str] | None = None,
    candidate_id: str = "",
) -> dict[str, Any]:
    """MANAGER WRITE: register and persist one proposed skill.

    Give ``candidate_id`` from ``aiworkhub_manager_skill_mine`` and the MECHANICAL
    dimensions are copied server-side from that candidate's measured draft --
    identity, version, scope, path_or_symbol, risk, stage. You then supply only
    the judgement: task_family, triggers, applicability, confidence,
    procedure_steps, avoid_rules. Passing a mechanical field that disagrees with
    the candidate is refused, never silently overridden. Without a candidate_id
    every field is required from the caller.

    CLOSED VOCABULARIES -- a value outside these is refused before any write:
      scope        repository | global
      risk         low | medium | high | critical
      stage        orientation | implementation | validation | review | rework
      task_family  analysis | bugfix | data_ml | docs | implementation |
                   performance | refactor | replay | security | test
      triggers     authority_boundary | code_change | combined_change |
                   concurrency | destructive_change | missing_validation |
                   public_api | release | schema_migration | security_sensitive |
                   clean_verdict_without_input_check | silently_bounded_population |
                   single_bucket_aggregate | swallowed_exception_default |
                   unknown_or_empty_result
      applicability
                   aggregation_reader | observability_surface | quality_gate |
                   readiness_preflight | authority_boundary_surface |
                   concurrency_surface | public_api_surface | release_surface |
                   security_surface | storage_schema_surface
      version      semver MAJOR.MINOR.PATCH with optional -prerelease/+build
      identity     ^[a-z][a-z0-9_.-]{0,127}$
      confidence   a finite float in [0, 1]
      path_or_symbol
                   a repository-RELATIVE path or symbol; absolute paths and ``..``
                   are refused

    The proposal is evidence-free and a duplicate identity/version is refused
    without overwriting the stored record. It is never ACTIVE on creation:
    activation needs accepted evidence from two DISTINCT actor identities and
    stays a separate manager decision.

    Args:
        identity: Skill identity, ^[a-z][a-z0-9_.-]{0,127}$; required unless candidate_id supplies it.
        version: Skill version, semver MAJOR.MINOR.PATCH with optional -prerelease/+build; required unless candidate_id supplies it.
        scope: Where the skill applies, repository or global; required unless candidate_id supplies it.
        task_family: Kind of work the skill covers: analysis, bugfix, data_ml, docs, implementation, performance, refactor, replay, security or test; always caller-supplied.
        path_or_symbol: Repository-relative path or symbol the skill concerns; absolute paths and .. are refused; required unless candidate_id supplies it.
        risk: Risk level, low, medium, high or critical; required unless candidate_id supplies it.
        stage: Workflow stage, orientation, implementation, validation, review or rework; required unless candidate_id supplies it.
        triggers: Conditions that select the skill, from the trigger vocabulary under CLOSED VOCABULARIES in this tool's description; other values are refused.
        confidence: Your confidence in the skill, a finite float in [0, 1]; default 0.0.
        applicability: Surfaces the skill applies to, from the applicability vocabulary under CLOSED VOCABULARIES in this tool's description; default none.
        procedure_steps: Steps the skill prescribes, as a list of strings; default none.
        avoid_rules: Things the skill says to avoid, as a list of strings; default none.
        preferred_tools: Tools the skill prefers, as a list of strings; default none.
        candidate_id: Candidate id from aiworkhub_manager_skill_mine; identity, version, scope, path_or_symbol, risk and stage are then copied from it and a conflicting value is refused; default empty.
    """

    return manager_skill_tools.propose(
        identity=identity,
        version=version,
        scope=scope,
        task_family=task_family,
        path_or_symbol=path_or_symbol,
        risk=risk,
        stage=stage,
        triggers=triggers,
        confidence=confidence,
        applicability=applicability,
        procedure_steps=procedure_steps,
        avoid_rules=avoid_rules,
        preferred_tools=preferred_tools,
        candidate_id=candidate_id,
    )


@mcp.tool()
def aiworkhub_manager_skill_add_evidence(
    identity: str,
    version: str,
    source: str,
    outcome: str,
    actor_id: str,
    note: str = "",
    resolve_negative_source: str = "",
) -> dict[str, Any]:
    """MANAGER WRITE: append one MANAGER evidence entry to a skill version.

    CLOSED VOCABULARIES -- a guess is refused before a turn is spent:
      outcome   accepted | negative
      actor_id  ^[a-z][a-z0-9_.-]{0,127}$, and it may NOT contain the reserved
                role tokens ``worker``, ``reviewer``, ``coordinator``, ``agent``
                or ``owner``. Those name a DERIVED identity read off a task
                card's own runner and can never be typed here.

    Two spellings of one manager are ONE actor: identities are compared in their
    canonical form, so ``manager.claude.7e`` and ``claude_manager_7e`` do not
    make an activation independent. Genuinely independent evidence comes from a
    card: it is appended automatically when a decision is recorded on a card the
    skill was injected into, and can be filed for one card at a time through the
    task-derived path.

    When ``resolve_negative_source`` is set, no row is appended: the one
    unresolved negative row with that source is marked resolved instead, with
    ``note`` as the REQUIRED reason (``source`` and ``outcome`` are ignored).

    Args:
        identity: Identity of the skill to add evidence to, as shown by aiworkhub_manager_skill_usage.
        version: Version of that skill identity the evidence applies to.
        source: Non-blank evidence anchor the entry rests on, for example a task card id; ignored when resolve_negative_source is set.
        outcome: Result the entry records, accepted or negative; ignored when resolve_negative_source is set.
        actor_id: Manager identity filing the entry, ^[a-z][a-z0-9_.-]{0,127}$ without the reserved tokens worker, reviewer, coordinator, agent or owner.
        note: Free-text note stored with the entry; default empty. It is the required reason when resolve_negative_source is set.
        resolve_negative_source: Source of the unresolved negative row to mark resolved, with note as the required reason, instead of appending a row; default empty appends.
    """

    if resolve_negative_source:
        return manager_skill_tools.resolve_negative_evidence(
            identity=identity,
            version=version,
            source=resolve_negative_source,
            reason=note,
            actor_id=actor_id,
        )
    return manager_skill_tools.add_evidence(
        identity=identity,
        version=version,
        source=source,
        outcome=outcome,
        actor_id=actor_id,
        note=note,
    )


@mcp.tool()
def aiworkhub_manager_skill_usage(min_accepted_evidence: int = 2) -> dict[str, Any]:
    """MANAGER READ: per-skill usage statistics, measured from the stored record.

    For every stored skill version: how many versions of that identity are
    proposed, its evidence rows split by outcome (accepted/negative), the number
    of CANONICAL independent actor identities its accepted evidence rests on (not
    the raw strings -- two spellings of one manager count once), the cards it was
    injected into according to the persisted selection receipts, whether it is
    injectable at all, and when it is not, the exact named reason:

      lifecycle_state_is_retired
      unresolved_negative_evidence
      activation_evidence_below_two_distinct_actors
      lifecycle_state_is_proposed_not_active

    Read-only. It never activates, retires or evidences anything.

    Args:
        min_accepted_evidence: Accepted-evidence threshold, default 2; it is only echoed back in the report and does not change any per-skill figure.
    """

    return manager_skill_tools.usage(min_accepted_evidence=min_accepted_evidence)


@mcp.tool()
def aiworkhub_manager_skill_activate(identity: str, version: str) -> dict[str, Any]:
    """MANAGER WRITE: activate a proposed skill, evidence-gated and fail-closed.

    The registry's activation threshold is enforced unchanged; when it is unmet
    the registry's own reason is returned and the stored record is left as it was.

    Args:
        identity: Identity of the skill to activate, as shown by aiworkhub_manager_skill_usage.
        version: Version of that skill identity to activate; it must still be in the proposed state.
    """

    return manager_skill_tools.activate(identity=identity, version=version)


@mcp.tool()
def aiworkhub_manager_skill_retire(identity: str, version: str, reason: str) -> dict[str, Any]:
    """MANAGER WRITE: retire an active skill, with a recorded reason.

    Only an ACTIVE stored skill retires; an unknown identity/version, a proposed
    record and an already retired record are refused with the registry's own
    reason and the stored record is left as it was. An active record whose
    evidence no longer supports activation retires as well.

    Args:
        identity: Identity of the skill to retire, as shown by aiworkhub_manager_skill_usage.
        version: Version of that skill identity to retire; it must be in the active state.
        reason: Required non-blank explanation of why the skill is retired, at most 500 characters; it is echoed back in the reply.
    """

    return manager_skill_tools.retire(identity=identity, version=version, reason=reason)


@mcp.tool()
def aiworkhub_manager_skill_mine(
    threshold: float = skill_miner.DEFAULT_THRESHOLD,
    min_cards: int = skill_miner.MIN_DISTINCT_CARDS,
    min_files: int = skill_miner.MIN_DISTINCT_FILES,
    include_sensitivity: bool = True,
) -> dict[str, Any]:
    """MANAGER READ: mine the correction record into gated skill PROPOSALS.

    Clusters every stored rejection instruction and adjudicated invariant by the
    RULE it asserts -- instance vocabulary (paths, identifiers, ids, digits) is
    deleted before anything is compared -- then promotes only families that
    recurred across at least ``min_cards`` distinct cards in ``min_files``
    distinct files. Each candidate carries the exact card ids and request ids
    where the rule was violated, plus a proposal draft whose closed-vocabulary
    selection dimensions are left blank for the manager to fill in.

    Read-only. It produces proposals, never activations: the returned draft
    reaches the store only if a manager proposes it through the skill-proposal step,
    and activation remains gated on
    evidence from two distinct actor identities.

    Args:
        threshold: Similarity threshold for grouping correction statements into rule families; default 0.22. Higher values yield fewer, tighter families.
        min_cards: Minimum distinct cards a family must recur across to become a candidate; default 3.
        min_files: Minimum distinct files a family must recur across to become a candidate; default 3.
        include_sensitivity: True (default) also returns how the family count changes across the 0.18-0.30 thresholds; false omits that curve.
    """

    return manager_skill_tools.mine(
        threshold=threshold,
        min_cards=min_cards,
        min_files=min_files,
        include_sensitivity=include_sensitivity,
    )


@mcp.tool()
def aiworkhub_manager_skill_retirement_report(
    min_anchors: int = skill_miner.MIN_RETIREMENT_ANCHORS,
    full: bool = False,
) -> dict[str, Any]:
    """MANAGER READ: measure every stored skill against its own failure class.

    Reports, per skill, whether it is injectable at all, the cards its evidence
    anchors to, and the adjudicated outcome of those cards. It also reports
    whether the injection denominator exists in this repository -- and when it
    does not, says so with both counts instead of computing a rate against a
    zero denominator. Verdicts are recommendations; retirement stays
    manager-gated through the skill retire tool (reached by aiworkhub_manager_call)
    and this never writes.

    Summary mode (default) folds each skill's ``evidence_anchors`` list to
    ``{count, sha256}`` (digest of its canonical JSON); ``full=true`` returns
    the anchor-card lists unchanged.

    Args:
        min_anchors: Minimum resolvable evidence-anchor cards a skill needs before it can get a verdict other than insufficient_evidence; default 3.
        full: True returns each skill's complete evidence_anchors card list; default false folds it to a count and sha256.
    """

    report = manager_skill_tools.retirement_report(min_anchors=min_anchors)
    if full:
        return report
    skills = report.get("skills")
    if not isinstance(skills, list):
        return report
    folded_skills = []
    for skill in skills:
        if not isinstance(skill, Mapping):
            folded_skills.append(skill)
            continue
        anchors = skill.get("evidence_anchors")
        if not isinstance(anchors, list):
            folded_skills.append(skill)
            continue
        folded = dict(skill)
        payload = json.dumps(
            anchors, sort_keys=True, separators=(",", ":"), default=str
        ).encode("utf-8")
        folded["evidence_anchors"] = {
            "count": len(anchors),
            "sha256": hashlib.sha256(payload).hexdigest(),
        }
        folded_skills.append(folded)
    return {**report, "skills": folded_skills}


@mcp.tool()
def aiworkhub_manager_skill_evidence_sweep(
    limit: int = manager_skill_tools.MAX_LEARNING_EVIDENCE_SWEEP,
    cursor: str = "",
) -> dict[str, Any]:
    """MANAGER WRITE: backfill learning-commit evidence for every recorded commit.

    Bounded and resumable like every other sweep here: pass back
    ``next_cursor`` to continue past a ledger larger than ``limit``. Reports
    ``skipped_by_reason`` (why a window's commit produced no row -- rejected,
    no selection vocabulary, and so on) and ``activated`` (every
    identity/version this window's evidence pushed across the registry's own
    two-actor activation gate). A second sweep over an unchanged window
    records nothing new and activates nothing twice.

    Args:
        limit: Maximum learning commits processed in this call; the default is also the ceiling, and larger values are clamped to it.
        cursor: The next_cursor returned by a previous sweep, to continue after the last commit it processed; blank starts from the first commit.
    """

    return manager_skill_tools.sweep_learning_commit_evidence(limit=limit, cursor=cursor)


def _manager_loop_repo_root(
    *, launching: bool = False
) -> tuple[Path | None, dict[str, Any] | None]:
    """The manager route gate every manager loop tool below shares.

    ``core.manager_bootstrap()`` is the route gate for every manager AI/
    recipe/skill tool (see its docstring); this mirrors ``manager_recipe_tools.
    _manager_context`` and ``manager_skill_tools._manager_context`` field for
    field -- a verified ``manager`` role AND a ``manager_route`` mapping
    carrying a non-empty session identity -- so a worker or unverified route,
    or a manager route missing its session id, is refused here before
    ``manager_loop_service`` ever sees it.

    ``launching`` tools (start/send/rotate) spawn the host CLI and write the
    loop's context, so they also need both process gates -- checked after the
    identity, so an unverified caller learns nothing about them.
    """

    route = core.manager_bootstrap()
    identity = route.get("manager_route") if isinstance(route, dict) else None
    if (
        not isinstance(route, dict)
        or route.get("role") != "manager"
        or not isinstance(identity, dict)
    ):
        return None, {"ok": False, "error": "verified_manager_identity_required"}
    session_id = str(identity.get("thread_id") or identity.get("session_id") or "").strip()
    if not session_id:
        return None, {"ok": False, "error": "manager_session_identity_missing"}
    if launching and os.environ.get("AIWORKHUB_ALLOW_LAUNCH") != "1":
        return None, {"ok": False, "error": "launch_gate_closed"}
    if launching and not core.writes_allowed():
        return None, {"ok": False, "error": "write_gate_closed"}
    return Path(str(route.get("repo") or core.repo_root())).resolve(), None


@mcp.tool()
def aiworkhub_manager_loop_start(backend_id: str, model: str) -> dict[str, Any]:
    """MANAGER WRITE: open the repository's one manager agent loop session.

    Args:
        backend_id: Id of the manager backend route to run the session on; required, non-blank.
        model: Model id on that backend; required, non-blank.
    """

    root, refusal = _manager_loop_repo_root(launching=True)
    if refusal is not None:
        return refusal
    return manager_loop_service.start(root, backend_id, model)


@mcp.tool()
def aiworkhub_manager_loop_ensure() -> dict[str, Any]:
    """MANAGER WRITE: attach to the repository's one passive manager conversation.

    Synchronous and provider-free: no backend is built and no model is
    called. Takes the launching gate like ``start`` because it persists the
    conversation record. The panel calls this on open instead of Start; the
    first ``send`` then pins the policy route and runs the turn.
    """

    root, refusal = _manager_loop_repo_root(launching=True)
    if refusal is not None:
        return refusal
    return manager_loop_service.ensure(root)


@mcp.tool()
def aiworkhub_manager_loop_restore() -> dict[str, Any]:
    """MANAGER WRITE: load the last manager conversation. Does not create one.

    Synchronous and provider-free. The panel calls this on open. The first
    ``send`` on a selected model opens the first session when none exists.
    """

    root, refusal = _manager_loop_repo_root(launching=True)
    if refusal is not None:
        return refusal
    return manager_loop_service.restore(root)


@mcp.tool()
def aiworkhub_manager_loop_rename(session_id: str, title: str) -> dict[str, Any]:
    """MANAGER WRITE: rename one saved manager conversation.

    Args:
        session_id: Id of the saved manager conversation to rename; a malformed id is refused as session_id_invalid.
        title: New display name; whitespace is collapsed and the text is cut to 80 characters.
    """

    root, refusal = _manager_loop_repo_root(launching=True)
    if refusal is not None:
        return refusal
    return manager_loop_service.rename_session(root, session_id, title)


@mcp.tool()
def aiworkhub_manager_loop_discard(session_id: str) -> dict[str, Any]:
    """MANAGER WRITE: delete one saved manager conversation.

    Args:
        session_id: Id of the saved manager conversation to delete; refused while a turn is running.
    """

    root, refusal = _manager_loop_repo_root(launching=True)
    if refusal is not None:
        return refusal
    return manager_loop_service.discard_session(root, session_id)


@mcp.tool()
def aiworkhub_manager_loop_continue(
    session_id: str, backend_id: str = "", model: str = ""
) -> dict[str, Any]:
    """MANAGER WRITE: continue one saved manager conversation.

    Synchronous and provider-free. The chosen record becomes the active
    session and the persisted selection. A picked backend_id/model is
    authorized and pinned on it without starting it; the pick renews the
    manager seat. Refused while a turn is running.

    Args:
        session_id: Id of the saved manager conversation to continue; a malformed id is refused as session_id_invalid.
        backend_id: Backend route id picked in the panel; give it together with model to pin that route on the conversation, or leave both blank to pin no route.
        model: Model id picked for backend_id; give both or neither.
    """

    root, refusal = _manager_loop_repo_root(launching=True)
    if refusal is not None:
        return refusal
    return manager_loop_service.continue_session(root, session_id, backend_id, model)


@mcp.tool()
def aiworkhub_manager_loop_new() -> dict[str, Any]:
    """MANAGER WRITE: close the current conversation and open a fresh passive one.

    Synchronous and provider-free. The displaced record gets a mechanical
    handoff. Refused while a turn is running.
    """

    root, refusal = _manager_loop_repo_root(launching=True)
    if refusal is not None:
        return refusal
    return manager_loop_service.begin_new(root)


@mcp.tool()
def aiworkhub_manager_loop_send(
    text: str,
    backend_id: str = "",
    model: str = "",
    reasoning: str = "",
    images: list[dict[str, str]] | None = None,
    client_id: str = "",
) -> dict[str, Any]:
    """MANAGER WRITE: run one manager turn in the background.

    Returns at once with ``state: "running"``. A call while a turn is already
    running is queued (``queued: true`` with its ``position``; at most 8, in
    memory only) and runs before the next callback wake; an unrunnable route
    is refused at once. Poll ``aiworkhub_manager_loop_status`` (its
    ``send_queue``) or ``aiworkhub_manager_loop_events`` for the outcome.

    ``backend_id``/``model`` carry the panel picker selection: the turn binds
    to that exact route (same route is a no-op, a switch re-opens with a
    mechanical handoff). Blank means "no selection" and keeps the legacy
    policy-default pin behavior. ``reasoning`` is the owner's depth choice.
    ``images`` attaches up to 4 png/jpeg/gif/webp images, each
    ``{"name": ..., "data": <base64>}`` within 5 MiB; claude_cli and
    codex_cli read them, other backends refuse them as the turn's error.

    Args:
        text: The owner's message for this turn; it must be non-blank when images are attached.
        backend_id: Backend route id chosen in the panel picker; give it together with model, or leave both blank to keep the policy-default route.
        model: Model id chosen in the panel picker for backend_id; give both or neither.
        reasoning: The owner's reasoning-depth choice for this turn; blank keeps the provider default.
        images: Up to 4 png, jpeg, gif or webp images, each an object with name (file name) and data (base64 content), at most 5 MiB each; only claude_cli and codex_cli read them.
        client_id: The panel's per-send id (1-64 characters of A-Z, a-z, 0-9, underscore or hyphen); it is echoed on that turn's user_message event and on a queue_dropped event so the panel settles the exact send. An invalid id is dropped and the send still runs; blank means none.
    """

    root, refusal = _manager_loop_repo_root(launching=True)
    if refusal is not None:
        return refusal
    attached = (images,) if images else ()
    return manager_loop_service.send(
        root,
        text,
        backend_id or None,
        model or None,
        reasoning or None,
        *attached,
        client_id=client_id,
    )


@mcp.tool()
def aiworkhub_manager_loop_rotate(reason: str, keep: str = "", drop: str = "") -> dict[str, Any]:
    """MANAGER WRITE: close the session with a handoff, in the background.

    Returns at once with ``state: "running"``; a call while a turn is already
    running is refused with ``manager_turn_in_progress`` and nothing is
    queued. The next ``aiworkhub_manager_loop_start`` opens a successor
    rehydrated from the handoff.

    Args:
        reason: Free-text reason recorded with the handoff request; whitespace is normalized, the text is cut to 200 characters, and a blank value is recorded as unspecified.
        keep: Optional text that must survive verbatim under the handoff's decisions/open; whitespace is normalized and the text is cut to 500 characters.
        drop: Optional text that may move to the archive as references only; whitespace is normalized and the text is cut to 500 characters.
    """

    root, refusal = _manager_loop_repo_root(launching=True)
    if refusal is not None:
        return refusal
    if keep or drop:
        return manager_loop_service.rotate(root, reason, keep=keep, drop=drop)
    return manager_loop_service.rotate(root, reason)


@mcp.tool()
def aiworkhub_manager_loop_status() -> dict[str, Any]:
    """MANAGER READ: the active session, whether a turn is running, queued owner sends, and the last turn's outcome.

    ``session`` is the Manager Chat session that this MCP server process's own
    orchestrator holds. It is null when the active session runs in another
    process, such as the VS Code panel's.
    ``sessions`` is the repository-wide session catalog across processes. Read
    it, or aiworkhub_manager_loop_events, to see a panel session.
    """

    root, refusal = _manager_loop_repo_root()
    if refusal is not None:
        return refusal
    return manager_loop_service.status(root)


@mcp.tool()
def aiworkhub_manager_loop_events(
    session_id: str, after_seq: int = 0, limit: int = 200
) -> dict[str, Any]:
    """MANAGER READ: bounded session events, for incremental client polling.

    Events with seq greater than after_seq, bounded to limit, and ``partial``:
    the running turn's streamed, unfinished text for this session, or null.
    The partial is display only; it is never persisted or sent to a model.

    Args:
        session_id: Id of the manager loop session to read, as returned by aiworkhub_manager_loop_status.
        after_seq: Return only events whose seq is greater than this value; default 0 starts from the first event. Pass the last seq already seen to poll incrementally.
        limit: Maximum events to return; default 200.
    """

    root, refusal = _manager_loop_repo_root()
    if refusal is not None:
        return refusal
    return manager_loop_service.events(root, session_id, after_seq=after_seq, limit=limit)


@mcp.tool()
def aiworkhub_manager_loop_close() -> dict[str, Any]:
    """MANAGER WRITE: release the backend and lock at shutdown, without a model turn."""

    root, refusal = _manager_loop_repo_root()
    if refusal is not None:
        return refusal
    return manager_loop_service.close(root)


@mcp.tool()
def aiworkhub_manager_loop_stop() -> dict[str, Any]:
    """MANAGER WRITE: end a running turn's CLI process now, without waiting for it."""

    root, refusal = _manager_loop_repo_root()
    if refusal is not None:
        return refusal
    return manager_loop_service.stop(root)


@mcp.tool()
def aiworkhub_manager_recipe_register(manifest: dict[str, Any]) -> dict[str, Any]:
    """MANAGER WRITE: register and persist one caller-defined tool recipe.

    ``manifest`` is the caller's complete recipe payload -- the exact shape
    ``aiworkhub_manager_recipe_show`` returns -- and no field of it is inferred
    or generated. An invalid manifest is refused with the tool_recipes module's
    own stable ``reason_code`` before any write, and a ``(id, version)`` that is
    already stored is refused without touching the stored row: a recipe version
    is immutable.

    This registers a DESCRIPTION of an invocation. It never runs one.

    Args:
        manifest: The complete recipe payload as a JSON object, in the exact shape aiworkhub_manager_recipe_show returns; no field is inferred or defaulted.
    """

    return manager_recipe_tools.register(manifest=manifest)


@mcp.tool()
def aiworkhub_manager_recipe_unregister(recipe_id: str, version: str) -> dict[str, Any]:
    """MANAGER WRITE: retire one project recipe version from this repository.

    Builtin catalogue entries are refused (``builtin_recipe``), as is an unknown
    or already retired ``(id, version)``; the stored row and its run receipts
    are kept, so a retired version can never be registered again -- an update
    is a new version plus unregister of the old one. The repository and actor
    come from the verified manager route, never from a parameter.

    Args:
        recipe_id: Exact id of the stored project recipe to retire.
        version: Exact stored version to retire; required, never inferred.
    """

    return manager_recipe_tools.unregister(recipe_id=recipe_id, version=version)


@mcp.tool()
def aiworkhub_manager_recipe_seed_canonical() -> dict[str, Any]:
    """MANAGER WRITE: install the catalogue of this repository's own invocations.

    Each entry of ``manager_recipe_tools.CANONICAL_RECIPES`` describes an argv
    vector AIWorkHub genuinely builds (the card validation commands, the worker
    worktree provisioning sequence, the finalization Git probes), naming its
    call site in its purpose. Idempotent: an entry already stored is reported as
    ``already_registered`` and its row is left untouched.

    Per-project, not a fixed list. The universal entries -- the git
    workspace/finalization/diff probes and the packaged ``aiworkhub.recipes.*``
    operator modules -- install everywhere. The entries that depend on a
    toolchain or on paths that must exist in THIS project install only when
    ``toolchain_authority`` measures them present, so a project without Node
    never receives ``validation.node_test``. ``withheld`` names every skipped
    entry with its measured reason.
    """

    return manager_recipe_tools.seed_canonical()


@mcp.tool()
def aiworkhub_manager_recipe_seed_plan() -> dict[str, Any]:
    """MANAGER READ: which catalogue entries THIS project would be seeded.

    The same per-project decision ``aiworkhub_manager_recipe_seed_canonical``
    makes, measured without making it: every eligible entry, every withheld one
    with the reason it was withheld, and the toolchain evidence behind both.
    Use it when onboarding a repository to see what it will get before anything
    is written.
    """

    return manager_recipe_tools.seed_plan()


@mcp.tool()
def aiworkhub_manager_recipe_list(limit: int = 100, offset: int = 0) -> dict[str, Any]:
    """MANAGER READ: bounded identity/contract listing of persisted recipes.

    Returns each manifest's identity, digest, purpose, risk, capabilities and
    parameter signature -- never its argv template. An empty store is a
    legitimate repository state and returns ``registry_count`` zero.

    Args:
        limit: Maximum recipes to return; default 100, clamped to 1-1000.
        offset: Number of recipes to skip before the first one returned, for paging; default 0.
    """

    return manager_recipe_tools.list_registered(limit=limit, offset=offset)


@mcp.tool()
def aiworkhub_manager_recipe_usage(
    limit: int = 100, since: str | None = None
) -> dict[str, Any]:
    """MANAGER READ: which registered recipes are actually used, and by whom.

    ``aiworkhub_manager_recipe_list`` answers how many recipes EXIST. This
    answers whether anything uses them: every registered recipe appears with
    its run count, how many DISTINCT verified actors ran it, its first and last
    run, its exit-code distribution and the bytes those runs returned -- and a
    recipe with no runs appears with ``used`` false rather than being omitted,
    because "registered and never run" is the actionable state.

    The actor on every receipt is derived by the server from the verified
    route, never from a caller-supplied string, so ``distinct_actors`` cannot
    be inflated by typing a new name. Runs recorded before actors existed are
    reported as ``unattributed_runs`` rather than credited to anyone.

    ``since`` is an ISO-8601 UTC timestamp bounding the evidence window;
    ``registered_count`` still covers every stored manifest, and ``window_only``
    marks the asymmetry.

    Args:
        limit: Maximum recipes to return; default 100, clamped to 1-1000.
        since: ISO-8601 UTC timestamp bounding the run evidence to runs from that time onward; registered_count still covers every stored recipe. Omit to count runs of all time.
    """

    return manager_recipe_tools.usage(limit=limit, since=since)


@mcp.tool()
def aiworkhub_manager_recipe_show(
    recipe_id: str, version: str | None = None
) -> dict[str, Any]:
    """MANAGER READ: one persisted recipe in its exact canonical manifest form.

    With ``version`` omitted the highest stored version wins, ordered by the
    registry's own version key. The returned ``manifest`` is exactly the payload
    the recipe digest hashes, so the reported digest is independently checkable.

    Args:
        recipe_id: Id of a persisted recipe, as listed by aiworkhub_manager_recipe_list.
        version: Recipe version to show, as listed by aiworkhub_manager_recipe_list; omit for the highest stored version.
    """

    return manager_recipe_tools.show(recipe_id=recipe_id, version=version)


@mcp.tool()
def aiworkhub_manager_recipe_run(
    recipe_id: str,
    version: str | None = None,
    params: dict[str, Any] | None = None,
    grant_capabilities: list[str] | None = None,
    detach: bool = False,
    accept_task_id: str | None = None,
    accept_request_id: str | None = None,
) -> dict[str, Any]:
    """MANAGER EXECUTE: run one PERSISTED recipe and return a bounded digest.

    What runs is the immutable stored manifest resolved from the registry, not
    a mapping typed at call time: ``argv[0]`` is a manifest literal, the vector
    is built from typed slots, and it is spawned as an execve list with no
    shell. Read-only by default -- ``tool_recipes.validate_invocation`` refuses
    a recipe whose declared capabilities ``grant_capabilities`` does not name,
    and a ``write``/``network`` recipe additionally requires the repository
    write gate to be open.

    A non-zero exit is a RESULT, not an error: the digest carries the return
    code, the duration, stdout/stderr tails capped at 4096 characters with
    explicit truncation flags, and the path plus SHA-256 of the full output
    file, so the whole stream stays retrievable without being carried here.
    Every run persists a ``tool_recipes`` invocation receipt.

    Args:
        recipe_id: Id of a persisted recipe, as listed by aiworkhub_manager_recipe_list.
        version: Recipe version to run, as listed by aiworkhub_manager_recipe_list; omit to run the highest stored version.
        params: Values for the recipe's typed argument slots, keyed by the slot names its manifest declares; omit when the recipe takes none.
        grant_capabilities: Capabilities granted to this run; it must name every capability the recipe declares. Omit for a read-only recipe; a write or network recipe also needs the repository write gate open.
        detach: When true, queue the run as a detached host process and return its run_id at once; read the outcome with aiworkhub_manager_recipe_run_status. At most one detached run per repository executes at a time.
        accept_task_id: Accept-gate binding, passed together with accept_request_id: the task whose review_ready candidate this run must cover. Implies detach; the recipe, version and params must equal .aiworkhub/config/accept_gate.json and the run executes on the combined candidate tree. Omit for an ordinary run.
        accept_request_id: Accept-gate binding, passed together with accept_task_id: the review_ready worker request whose exact candidate this run is bound to. Accept is refused until this run completed with returncode 0 on that candidate.
    """

    return manager_recipe_tools.run(
        recipe_id=recipe_id,
        version=version,
        params=params or {},
        grant_capabilities=grant_capabilities or [],
        detach=detach,
        accept_task_id=accept_task_id,
        accept_request_id=accept_request_id,
    )


@mcp.tool()
def aiworkhub_manager_recipe_run_status(
    run_id: str,
    wait_seconds: float = 0,
) -> dict[str, Any]:
    """MANAGER READ: the state of one detached recipe run, optionally waiting for it to finish.

    Returns the run's state (queued, waiting_memory, running, completed, failed,
    refused or lost). A completed run carries the same bounded digest the
    synchronous aiworkhub_manager_recipe_run returns, plus the child log path. A
    run whose process died before finishing reads as lost.

    Args:
        run_id: The 32-character lowercase hex run_id returned by aiworkhub_manager_recipe_run with detach=true.
        wait_seconds: Seconds to wait for a terminal state before returning the current one; clamped to 0-300.
    """

    return manager_recipe_tools.run_status(run_id=run_id, wait_seconds=wait_seconds)


@mcp.tool()
def aiworkhub_manager_host_job_start(
    steps: list[dict[str, Any]] | None = None,
    commit: str = "HEAD",
    on_fail: str | None = None,
    promote_allowed: list[str] | None = None,
    callback_task_id: str | None = None,
    callback_provider: str | None = None,
    callback_thread_id: str | None = None,
    resume_job_id: str | None = None,
    resume_from: str | None = None,
    resource_wait_seconds: float | None = None,
    resources: dict[str, Any] | None = None,
    candidate: str | None = None,
    gate: bool = False,
    outputs: list[str] | None = None,
) -> dict[str, Any]:
    """MANAGER EXECUTE: start (or resume) one detached host job of ordered argv steps.

    Use this when a build -> measure -> decide -> rollback sequence must run on
    the host instead of chaining recipe runs by hand. The job runs on ONE pinned
    commit (``commit`` resolved to a full object id at start) in a hub-owned
    scratch tree under the repository's runtime area, never the canonical tree,
    holding the hub cpu_heavy lease while its steps run. Every ``run`` step is an
    argv list checked by the validation-command parser and spawned without a
    shell. ``decide`` steps read a JSON file an earlier step wrote and map the
    value at ``path`` to the next step (``$end`` ends the job); ``promote`` steps
    copy declared outputs back to canonical only inside ``promote_allowed``. One
    durable record and one receipt per job; poll aiworkhub_manager_host_job_status.

    Args:
        steps: Ordered step objects: {name, kind: run|decide|promote, argv (run), cwd (run, relative), next, file/path/map/default (decide), paths (promote)}. Omit when resuming.
        commit: Commit-ish to pin the job tree to; resolved once at start; default HEAD.
        on_fail: Name of a run step executed when any step exits non-zero or fails.
        promote_allowed: Relative path patterns a promote step may copy back to the canonical tree.
        callback_task_id: Task id the finished job's manager callback is filed under; omit for no callback.
        callback_provider: Manager provider of the callback route (for example codex or claude).
        callback_thread_id: Manager thread or session id the callback is routed to.
        resume_job_id: Job id to resume in its same tree instead of starting a new job.
        resume_from: Step name the resumed job restarts from; required with resume_job_id.
        resource_wait_seconds: Longest wait for the cpu_heavy lease without queue progress, in seconds; 0 means no deadline; omit for the hub default (6 hours). On resume, replaces the job's recorded value when given; omitted keeps it. An expiry fails the job with failure_reason resource_wait_timeout.
        resources: The job's declared {ram_gb, cores, gpu}; admission never overcommits declared RAM/GPUs. Omit for the run steps' own declarations or an exclusive lease. On resume the recorded value stays; a different one is refused.
        candidate: Request id of a review_ready candidate to run on instead of a commit: HEAD, canonical's uncommitted delta, then the sealed candidate paths, digest-verified; an unknown, drifted or non-review_ready request is refused. Excludes commit and promote steps.
        gate: Set true with candidate to register this job as a host check: aiworkhub_agent_accept_review of that task refuses (host_check_pending / host_check_failed) until a gating job finished green on that exact candidate digest. Default false.
        outputs: Relative tree paths (with candidate) copied out of the job tree when it finishes green and filed with the receipt on the candidate's evidence; a missing one fails the job.
    """

    from . import host_job

    callback = None
    if callback_task_id or callback_thread_id:
        callback = {
            "task_id": callback_task_id or "",
            "provider": callback_provider or "",
            "thread_id": callback_thread_id or "",
        }
    return host_job.start_reply(
        core.repo_root(),
        steps=steps,
        commit=commit,
        on_fail=on_fail,
        promote_allowed=promote_allowed,
        callback=callback,
        resume_job_id=resume_job_id,
        resume_from=resume_from,
        resource_wait_seconds=resource_wait_seconds,
        resources=resources,
        candidate=candidate,
        gate=gate,
        outputs=outputs,
    )


@mcp.tool()
def aiworkhub_manager_host_job_status(
    job_id: str = "", wait_seconds: float = 0, limit: int = 0, detail: str = "brief",
) -> dict[str, Any]:
    """MANAGER READ: one host job's durable record, or the list of jobs when job_id is empty.

    Use this after aiworkhub_manager_host_job_start to follow a job: state
    (queued, waiting_resource, running, completed, failed, cancelled or lost),
    the pinned commit, every step row with its rc, start/end, wall time and its
    log as {bytes, sha256}, the decide verdict, changed files and the callback
    outcome. A job whose processes died before finishing reads as lost.
    detail='brief' (the default) keeps polls small: the log excerpts and the
    step spec/argv are left out. detail='full' returns the whole durable record,
    including each row's bounded log head/tail.

    Without job_id it lists the repository's jobs, most recently updated first,
    to find a lost job_id or see what a restart left behind: observed state,
    running or last step, timestamps, owner_task_id, whether the job is
    resumable, and needs_manual_resume (why the automatic resume after a restart
    refused it). truncated says older jobs were left out. Writes nothing.

    Args:
        job_id: The 32-character lowercase hex job_id returned by aiworkhub_manager_host_job_start; empty lists jobs.
        wait_seconds: Seconds to wait for a terminal state before returning the current one; clamped to 0-300; ignored when listing.
        limit: Maximum jobs to list, capped at 200; 0 means the default of 50; ignored with a job_id.
        detail: 'brief' (default) folds each step log to {bytes, sha256}; 'full' returns the whole record with log head/tail; ignored when listing.
    """

    from . import host_job

    if not job_id.strip():
        return host_job.list_reply(core.repo_root(), limit=limit or host_job.DEFAULT_LIST_JOBS)
    return host_job.status_reply(core.repo_root(), job_id, wait_seconds=wait_seconds, detail=detail)


@mcp.tool()
def aiworkhub_manager_host_job_cancel(job_id: str) -> dict[str, Any]:
    """MANAGER EXECUTE: cancel a running host job, killing its process tree.

    Use this instead of killing processes by hand: the job's child and its
    running step's whole process tree are terminated, the cpu_heavy lease is
    released, and the job is marked cancelled. The record, receipt and scratch
    tree are kept, so aiworkhub_manager_host_job_start with resume_job_id can
    restart it from any step.

    Args:
        job_id: The 32-character lowercase hex job_id returned by aiworkhub_manager_host_job_start.
    """

    from . import host_job

    return host_job.cancel_reply(core.repo_root(), job_id)


def _hub_mail_local(
    *, writing: bool, ensure_listener: bool = True,
) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
    """The gate every hub mail tool shares: write gate, verified route, hub id.

    ``send``/``archive`` refuse while the write gate is closed before anything
    else; then the verified manager route (``_manager_loop_repo_root``) binds
    the repository, and its own manifest ``repo_id`` is this hub's identity.
    A verified call also restarts a listener the owner enabled that stopped.
    """

    root, refusal = _manager_write_root("hub_mail_write_off_seat", writing=writing)
    if refusal is not None:
        return None, refusal
    if ensure_listener:
        hub_mail_net.ensure_listener()
    return hub_mail.local_hub(root)


@mcp.tool()
def aiworkhub_manager_hub_mail_send(
    to_hub_id: str,
    kind: str,
    subject: str,
    body: str,
    attachments: list[dict[str, str]] | None = None,
    in_reply_to: str | None = None,
    status: str | None = None,
    fixed_in: str | None = None,
) -> dict[str, Any]:
    """MANAGER WRITE: mail one signed WorkHub Mail envelope to another hub on this machine.

    The recipient must be a hub known to the shared router registry, and
    never this hub itself. Subject, body and attachment text are secret-redacted
    before the envelope is signed and spooled; any refusal names its reason and
    writes nothing. The returned mail carries ``untrusted_data: true``.

    Args:
        to_hub_id: Router repo_id (repo_ plus 32 hex) of the recipient hub; must be a known hub and not this one.
        kind: problem_report, status_receipt or note.
        subject: Non-blank subject line, at most 300 characters after redaction.
        body: Mail text, at most 64 KiB UTF-8 after redaction.
        attachments: At most 8 objects {name, text, sha256?}; text at most 256 KiB, and a given sha256 must match the text. Omit for none.
        in_reply_to: message_id of a mail in this hub's inbox, archive or outbox to thread the reply under; omit to open a new thread.
        status: Required for status_receipt and refused otherwise: accepted, rejected, needs_info or fixed_in.
        fixed_in: Version string the fix shipped in; required with status fixed_in and refused otherwise.
    """

    local, refusal = _hub_mail_local(writing=True)
    if refusal is not None:
        return refusal
    return hub_mail.send(
        local=local, to_hub_id=to_hub_id, kind=kind, subject=subject, body=body,
        attachments=attachments, in_reply_to=in_reply_to, status=status,
        fixed_in=fixed_in,
    )


_HUB_MAIL_INBOX_ACTIONS = ("list", "show", "archive")
_HUB_MAIL_PEER_ACTIONS = ("list", "discover", "requests", "pair", "reject", "forget")
_HUB_MAIL_PEER_WRITES = frozenset({"discover", "pair", "reject", "forget"})


@mcp.tool()
def aiworkhub_manager_hub_mail_inbox(
    action: str = "list",
    message_id: str | None = None,
    limit: int = 50,
    include_archived: bool = False,
) -> dict[str, Any]:
    """MANAGER WRITE: list, read or archive this hub's received WorkHub Mail.

    Only action=archive writes (it needs the open write gate); list and show
    only read. Every inbox file is checked (schema, kind, sizes, signature,
    expiry and recipient); an invalid one is moved to quarantine with a reason
    and counted in ``quarantined_count``. Each listed mail carries
    ``untrusted_data: true`` and omits its body; action=show returns the full
    text. An unknown action returns ``hub_mail_inbox_action_invalid``.

    Args:
        action: list (default), show or archive.
        message_id: The 32-hex message_id of a mail as listed by action=list; required for show and archive, ignored by list.
        limit: For list only: maximum mails to return, newest first; default 50, clamped to 1-200.
        include_archived: For list only: set true to list archived mail as well as the inbox; default false.
    """

    if action not in _HUB_MAIL_INBOX_ACTIONS:
        return {"ok": False, "error": "hub_mail_inbox_action_invalid", "allowed": list(_HUB_MAIL_INBOX_ACTIONS)}
    local, refusal = _hub_mail_local(writing=action == "archive")
    if refusal is not None:
        return refusal
    if action == "list":
        return hub_mail.inbox(
            local_hub_id=local["hub_id"], limit=limit, include_archived=include_archived
        )
    if not message_id:
        return {"ok": False, "error": "message_id_required"}
    if action == "show":
        return hub_mail.show(local_hub_id=local["hub_id"], message_id=message_id)
    return hub_mail.archive(local_hub_id=local["hub_id"], message_id=message_id)


@mcp.tool()
def aiworkhub_manager_hub_mail_peers(
    action: str = "list",
    address: str | None = None,
    request_id: str | None = None,
    peer_id: str | None = None,
    limit: int = 64,
) -> dict[str, Any]:
    """MANAGER WRITE: find, pair with, reject or forget machines for WorkHub Mail.

    Pairing is code-free: nothing is ever typed or shared. action=pair sends a
    request to a machine and returns a 6-digit SAS. Accepting is the owner's
    step in VS Code (the notification or the Hub Mail card) after comparing the
    SAS, so a model never completes a pairing. An incoming request appears
    under action=requests with its SAS. Only discover, pair, reject and forget
    write (they need the open write gate and are refused from a Manager Chat
    seat); list and requests only read. Peers never include secrets, and
    labels, repo names and discovery replies are untrusted display text: mail
    routes strictly by hub_id. An unknown action, including accept, returns
    ``hub_mail_peers_action_invalid``.

    Args:
        action: list (default; paired machines), discover (hints for machines on the LAN), requests (pending incoming pair requests), pair, reject or forget.
        address: For pair: the other machine's listener address as host:port (or [ipv6]:port), taken from discover or entered by hand.
        request_id: For reject: the request_id of a pending incoming request listed by action=requests.
        peer_id: For forget: the machine_id (32 hex) of a paired machine listed by action=list.
        limit: For list only: maximum peers to return; default 64, clamped to 1-64.
    """

    if action not in _HUB_MAIL_PEER_ACTIONS:
        return {"ok": False, "error": "hub_mail_peers_action_invalid", "allowed": list(_HUB_MAIL_PEER_ACTIONS)}
    _, refusal = _hub_mail_local(writing=action in _HUB_MAIL_PEER_WRITES)
    if refusal is not None:
        return refusal
    if action == "list":
        listing = hub_mail_net.peers()
        if listing.get("ok"):
            bounded = max(1, min(int(limit or 64), hub_mail_net.MAX_PEERS))
            listing["truncated"] = len(listing["peers"]) > bounded
            listing["peers"] = listing["peers"][:bounded]
        return listing
    if action == "discover":
        return hub_mail_net.discover()
    if action == "requests":
        return hub_mail_net.pair_requests()
    if action == "pair":
        return hub_mail_net.pair(address) if address else {"ok": False, "error": "address_required"}
    if action == "forget":
        return hub_mail_net.forget_peer(peer_id) if peer_id else {"ok": False, "error": "peer_id_required"}
    if not request_id:
        return {"ok": False, "error": "request_id_required"}
    return hub_mail_net.reject(request_id)


@mcp.tool()
def aiworkhub_vscode_lm_worker_tool(
    request_id: str,
    tool_name: str,
    tool_input: dict[str, Any],
) -> dict[str, Any]:
    """PRIVATE BRIDGE: execute one active GLM call with worker-scoped audit authority.

    Args:
        request_id: Id of the active worker request this call belongs to, 32 lowercase hex characters; any other value is refused with worker_bridge_request_id_invalid.
        tool_name: Name of the tool the worker is calling.
        tool_input: Arguments for that tool, as a JSON object.
    """

    return process_launcher.default_manager().invoke_vscode_lm_worker_tool(
        request_id=request_id,
        tool_name=tool_name,
        tool_input=tool_input,
    )


def _known_repositories(limit: int, include_inactive: bool) -> dict[str, Any]:
    """The one repository-listing body both tool names expose.

    ``aiworkhub_router_known_repositories`` and ``aiworkhub_repo_list`` had
    byte-identical bodies. Two tool names answering one question is a choice;
    two copies of the answer is how they start disagreeing, and a model calling
    either has no way to know which one drifted.
    """

    return shared_router.list_known_repositories(
        current_root=core.repo_root(),
        limit=limit,
        include_inactive=include_inactive,
    )


@mcp.tool()
def aiworkhub_router_known_repositories(limit: int = 64, include_inactive: bool = False) -> dict[str, Any]:
    """READ-ONLY: bounded shared registry of live AIWorkHub repository routes.

    This is discovery only.  Task storage and task mutation remain scoped to
    the current repository's own ``.aiworkhub`` MCP child.

    Args:
        limit: Maximum registry records to read, newest first; default 64, clamped to 1-256.
        include_inactive: True also lists routes whose extension host is not alive or is stale; default false keeps only live routes and the current repository (the rest are summarized under inactive).
    """

    return _known_repositories(limit, include_inactive)


@mcp.tool()
def aiworkhub_repo_list(limit: int = 64, include_inactive: bool = False) -> dict[str, Any]:
    """READ-ONLY: bounded live repository identities available to this manager.

    Args:
        limit: Maximum registry records to read, newest first; default 64, clamped to 1-256.
        include_inactive: True also lists routes whose extension host is not alive or is stale; default false keeps only live routes and the current repository (the rest are summarized under inactive).
    """

    return _known_repositories(limit, include_inactive)


@mcp.tool()
def aiworkhub_repo_current() -> dict[str, Any]:
    """READ-ONLY: exact current repository, binding source, and manager route."""

    return core.repository_current()


@mcp.tool()
def aiworkhub_repo_switch(repo_id: str) -> dict[str, Any]:
    """MANAGER OPERATION: atomically switch to one live manager-owned repo_id.

    Args:
        repo_id: Repository id of a live repository route (repo_ followed by 32 lowercase hex characters), taken from the repo_id field of aiworkhub_repo_list. A path is not accepted.
    """

    return core.repository_switch(repo_id)


class _StdioFieldHint:
    """Hashable stand-in for pydantic Field metadata when the SDK is absent."""

    __slots__ = ("description", "examples")

    def __init__(self, description: str, examples: list[Any]) -> None:
        self.description = description
        self.examples = examples


def _task_create_hint(description: str, examples: list[Any]) -> Any:
    """Field metadata under the SDK; a description carrier for the stdlib tools/list."""
    if not _MCP_SDK_AVAILABLE:
        return _StdioFieldHint(description, examples)
    from pydantic import Field

    return Field(description=description, examples=examples or None)


@mcp.tool()
@_serialize_task_lifecycle_write
def aiworkhub_task_create(
    task_id: typing.Annotated[str, _task_create_hint(
        "Unique card id: up to 256 characters of letters, digits, '_', '.', ':' or '-', "
        "starting with a letter or digit. An existing id is never overwritten.",
        ["EXPORT_RETRY_1"],
    )],
    title: typing.Annotated[str, _task_create_hint(
        "Short card title, 1-300 characters.",
        ["Add retry to the export job"],
    )],
    runner: typing.Annotated[str, _task_create_hint(
        "Worker execution identity from aiworkhub_manager_workforce_rank "
        "launch_contract.runner; up to 128 characters, same character set as task_id. "
        "The value codex is reserved for the manager and rejected for worker cards.",
        [],
    )],
    topic: typing.Annotated[str, _task_create_hint(
        "Topic that groups related cards: up to 128 characters, same character set as task_id.",
        ["export-reliability"],
    )],
    objective: typing.Annotated[str, _task_create_hint(
        "What the worker must achieve, 1-4000 characters. Naming a forbidden path here is "
        "refused as a contradiction.",
        ["Retry transient storage errors in the export job up to three times."],
    )],
    acceptance: typing.Annotated[list[str], _task_create_hint(
        "Acceptance criteria the finished work is reviewed against: 1-128 entries of up to "
        "1000 characters each. Required.",
        [["Export retries a transient storage error up to three times"]],
    )],
    allowed_writes: typing.Annotated[list[str], _task_create_hint(
        "Repo-relative file paths or glob patterns the worker may write: up to 128 entries of up "
        "to 1000 characters each; absolute paths, '..' and directories are refused. Empty only "
        "together with read_only=true.",
        [["src/app/export.py", "tests/test_export.py"]],
    )],
    forbidden: typing.Annotated[list[str] | None, _task_create_hint(
        "Repo-relative paths or globs the worker must not touch, up to 128. Forbidden paths are "
        "never written AND never readable by the worker's read tools; they do not change which "
        "files are on disk. A card whose writes, outputs, objective or validation overlap one is "
        "refused. For inputs the worker must read but not change, use immutable_inputs: a "
        "forbidden glob over read_first, immutable_inputs, materialize or a validation file "
        "operand still creates the card and returns forbidden_overlaps_declared_input:<field>:<path> "
        "in forbidden_overlap_warnings. Omit for none.",
        [["src/app/auth.py"]],
    )] = None,
    required_outputs: typing.Annotated[list[str] | None, _task_create_hint(
        "Repo-relative file paths or glob patterns the finished work must change, each covered "
        "by allowed_writes; up to 128. Put prose outcomes in acceptance, not here: mixing prose "
        "in is rejected before a provider run is launched. Empty is accepted only for read_only "
        "cards, where template classification matches a contract that declares that default "
        "itself (e.g. implementation_with_tests/cross_boundary_bugfix, NF-2026-00456) or where "
        "an explicit in-scope mandatory list resolves that way; every other writable outcome, "
        "including the audited custom-escape path, requires a non-empty list (NF-2026-00772).",
        [["src/app/export.py"]],
    )] = None,
    allow_empty_required_outputs: typing.Annotated[list[str] | None, _task_create_hint(
        "Exact repo-relative paths (no globs) of required outputs that may deliberately end up "
        "zero bytes, each covered by required_outputs and allowed_writes. Never inferred.",
        [["tests/fixtures/empty.txt"]],
    )] = None,
    allow_unchanged_required_outputs: typing.Annotated[list[str] | None, _task_create_hint(
        "Exact repo-relative paths (no globs) of required outputs that are evidence "
        "inputs/outputs permitted to stay byte-identical to both launch baselines, each listed "
        "exactly in required_outputs and allowed_writes; they are verified and hashed but never "
        "promoted. Never inferred; use apply_contract_patch instead to name them by digest, "
        "never both.",
        [["docs/export_contract.md"]],
    )] = None,
    validation: typing.Annotated[list[str] | None, _task_create_hint(
        "shell-free executable commands, one per entry; no environment assignments, "
        "pipes, redirects, or command chaining. Set environment outside validation argv.",
        [["python -m pytest -q tests/test_example.py"]],
    )] = None,
    priority: typing.Annotated[str, _task_create_hint(
        "Scheduling priority: low, normal (default), high or critical. Case and surrounding "
        "space are normalized.",
        ["normal", "high"],
    )] = "normal",
    task_type: typing.Annotated[str, _task_create_hint(
        "Card type: code (default; a writable code card must declare validation), "
        "data_classification or research. Case and surrounding space are normalized.",
        ["code", "research"],
    )] = "code",
    depends_on: typing.Annotated[list[str] | None, _task_create_hint(
        "Other task_ids in this repo that must finish before this card is Plan-DAG ready. "
        "Omit for no dependencies.",
        [["EXPORT_RETRY_0"]],
    )] = None,
    read_first: typing.Annotated[list[str] | None, _task_create_hint(
        "Repo-relative files the worker should read first, up to 128 entries of up to 1000 "
        "characters each. Omit for none.",
        [["src/app/export.py"]],
    )] = None,
    immutable_inputs: typing.Annotated[list[str] | None, _task_create_hint(
        "Existing repo-relative files the worker may read but must not change. Omit for none.",
        [["docs/export_contract.md"]],
    )] = None,
    read_only: typing.Annotated[bool, _task_create_hint(
        "True for a card that deliberately writes nothing: allowed_writes and required_outputs "
        "must then both be empty. Never inferred; default false.",
        [False],
    )] = False,
    max_live_tokens: typing.Annotated[int | None, _task_create_hint(
        "Exact live-token cap (1-100000000), only when the owner explicitly requests one or a "
        "repository policy pre-registers one. Omit for uncapped; never estimate, infer or "
        "auto-assign a cap from task complexity, model, historical usage or cost. An authorized "
        "cap is enforced only when the selected provider exposes structured usage while "
        "running; terminal-only usage remains posthoc evidence, never a false live-enforcement "
        "claim.",
        [50000],
    )] = None,
    work_kind: typing.Annotated[str, _task_create_hint(
        "Accepted work_kind values: " + ", ".join(quality_evidence.WORK_KINDS)
        + ". Case and surrounding space are normalized by core; never infer from prose.",
        ["generic", "bugfix"],
    )] = "generic",
    validation_roles: typing.Annotated[list[str] | None, _task_create_hint(
        "Accepted validation_roles: " + ", ".join(quality_evidence.VALIDATION_ROLES)
        + ". Supply one role per validation command. Required: bugfix=reproduction+regression; "
        "refactor=parity; performance=baseline+delta; security=negative_fixture; "
        "data_ml=schema+distribution. One command may declare a combined role joined by '+', e.g. a bugfix with one test uses validation_roles=['reproduction+regression']. Case and surrounding space are normalized by core. "
        "suite_vs_base: a pytest command that passes when every failing test also fails on the candidate's base.",
        [["reproduction", "regression"], ["generic"]],
    )] = None,
    risk_tier: typing.Annotated[str | None, _task_create_hint(
        "Optional explicit risk-tier floor (routing/economic evidence): low, medium, high or "
        "critical. Never inferred from priority or prose; omitted historical cards remain "
        "unknown. The observed write scope may raise it but never lower it. Omit to derive it "
        "from the scope.",
        ["high"],
    )] = None,
    difficulty: typing.Annotated[str | None, _task_create_hint(
        "Accepted difficulty values: bounded, standard, complex. Optional; omitted remains "
        "undeclared, never inferred. Case and surrounding space are normalized by core.",
        ["standard", "bounded"],
    )] = None,
    skill_task_family: typing.Annotated[str | None, _task_create_hint(
        "Skill family: analysis, bugfix, data_ml, docs, implementation, performance, refactor, "
        "replay, security or test; an unknown token is refused. Derivable from the template and "
        "the write set, so it may be omitted.",
        ["implementation"],
    )] = None,
    skill_stage: typing.Annotated[str | None, _task_create_hint(
        "Worker workflow stage to select skills for: orientation, implementation, validation, "
        "review or rework (not the card status); an unknown token is refused. Not derivable: "
        "omitting skill_stage, skill_triggers and skill_applicability selects no skill.",
        ["implementation"],
    )] = None,
    skill_triggers: typing.Annotated[list[str] | None, _task_create_hint(
        "Observable conditions that make a skill relevant, from a closed vocabulary (e.g. "
        "code_change, public_api, security_sensitive, concurrency); at most 16, an unknown token "
        "is refused. Not derivable.",
        [["code_change", "public_api"]],
    )] = None,
    skill_applicability: typing.Annotated[list[str] | None, _task_create_hint(
        "Surface kinds a skill applies to, from a closed vocabulary (e.g. quality_gate, "
        "public_api_surface, security_surface, storage_schema_surface); at most 16, an unknown "
        "token is refused. Not derivable.",
        [["public_api_surface"]],
    )] = None,
    skill_path_scope: typing.Annotated[str | None, _task_create_hint(
        "Repo-relative path or symbol that scopes skill selection; absolute paths and '..' are "
        "refused. Derivable from the write set, so it may be omitted.",
        ["src/app/export.py"],
    )] = None,
    custom_template_escape: typing.Annotated[str | None, _task_create_hint(
        "Explicit audited escape token: " + task_templates.AUDITED_CUSTOM_ESCAPE
        + ". Only for deliberately audited unclassified cards, not an automatic bypass. "
        "Writable escaped cards require non-empty required_outputs covered by allowed_writes.",
        [task_templates.AUDITED_CUSTOM_ESCAPE],
    )] = None,
    apply_contract_patch: typing.Annotated[str | None, _task_create_hint(
        "sha256 digest of a contract patch a finalizer already published; it supplies "
        "allow_unchanged_required_outputs by reference and is never applied automatically. "
        "Naming both the digest and allow_unchanged_required_outputs is refused. Omit for none.",
        [],
    )] = None,
    echo_card: typing.Annotated[bool, _task_create_hint(
        "Set true to return the full CLI envelope with the persisted card in stdout instead of "
        "the compact creation receipt. Default false.",
        [False],
    )] = False,
    wave_goal_binding: typing.Annotated[dict[str, Any] | None, _task_create_hint(
        "Exactly {roadmap_id, goal_id, predecessor_task_id}: makes this card the active wave "
        "goal's current task in place of the predecessor. Never inferred from a title, topic, "
        "version suffix or prose; a malformed binding is refused and the receipt names its "
        "state. Omit for none.",
        [{"roadmap_id": "RM-2026-00001", "goal_id": "G1", "predecessor_task_id": "EXPORT_RETRY_0"}],
    )] = None,
    read_roots: typing.Annotated[list[str] | None, _task_create_hint(
        "Up to 16 absolute host directories OUTSIDE the worktree the provider worker may READ "
        "(runtime data), granted read-only on Windows AppContainer and Linux Landlock. "
        "Refused with "
        "read_root_invalid:<reason>:<path> when not an existing plain directory, or when it is a "
        "volume/UNC root, reparse point, .git/.aiworkhub path, the repo root or its parent, "
        "another git repository, the home directory or its credential folders. Omit for none.",
        [["E:\\RuntimeData"]],
    )] = None,
    deny_read: typing.Annotated[list[str] | None, _task_create_hint(
        "Up to 32 repo-style POSIX globs (*, ?, [..], ** segments; a glob without '/' matches "
        "a basename at any depth) whose matching files in the worktree and read_roots are made "
        "unreadable to the worker: a Landlock read layer on Linux, an explicit deny ACE on "
        "Windows AppContainer, refused on any other backend. Refused with "
        "deny_read_invalid:<reason>:<glob>. Omit for none.",
        [["secrets/*.pem", ".env"]],
    )] = None,
    host_commands: typing.Annotated[list[list[str]] | None, _task_create_hint(
        "Up to 16 argv lists the coordinator runs in order on a FULL candidate tree after "
        "review_ready (same parser rules as validation commands, no env/cd prefixes). Files they "
        "create inside allowed_writes join the candidate; others are only reported. Refused with "
        "host_command_invalid:<index>:<reason>. Omit for none.",
        [[["python", "-m", "tools.generate_schema"]]],
    )] = None,
    host_sweep: typing.Annotated[dict[str, Any] | None, _task_create_hint(
        "{tests: up to 512 pytest node ids or files, processes: int} run sharded on the full "
        "candidate tree, processes capped at the core count minus 25% headroom; a test red on "
        "base too is not a candidate failure. Refused with host_sweep_<field>_invalid. Omit for none.",
        [{"tests": ["tests/test_mod.py"], "processes": 4}],
    )] = None,
    resource_class: typing.Annotated[str | None, _task_create_hint(
        "'benchmark' runs this card's full-snapshot validations holding every host heavy "
        "slot exclusively, so no other heavy run shares the host while it measures. Any "
        "other value is refused with resource_class_invalid. Omit to share slots as usual.",
        ["benchmark"],
    )] = None,
    materialize: typing.Annotated[list[str] | None, _task_create_hint(
        "Up to 64 repo-relative globs materialized (present, read-only by scope) in the sparse "
        "worker, validation and reproduction trees in addition to the declared closure, e.g. "
        "committed configs/models/eval data. Same path rules as allowed_writes; refused with "
        "materialize_invalid:<reason>:<value> when absolute, containing .. or .git, or too many. "
        "Writes stay limited to allowed_writes; forbidden paths are never materialized. Omit for none.",
        [["configs/**"]],
    )] = None,
    checkout: typing.Annotated[str | None, _task_create_hint(
        "Worker tree checkout: sparse (default, declared closure only) or full (whole HEAD tree "
        "minus forbidden paths). Writes stay limited to allowed_writes either way. Refused with "
        "checkout_invalid:unknown_value:<value>. Omit for sparse.",
        ["full"],
    )] = None,
    evidence: typing.Annotated[str | None, _task_create_hint(
        "Optional supporting evidence for the worker (measurements, logs, reproduction "
        "notes), up to 16000 characters after stripping; tab/newline are kept, other control "
        "characters are refused. Stored on the card and placed in the worker's task contract "
        "after the objective. The objective keeps its own limit. Omit for none.",
        ["pytest tests/test_export.py::test_retry fails: TimeoutError after 1 attempt"],
    )] = None,
    blind: typing.Annotated[bool, _task_create_hint(
        "true writes project_context.blind on the card: the worker sees only its own "
        "contract (no injected context; AI memory, KB and session reads refused). A "
        "non-boolean is refused with project_context.blind_must_be_bool. Default false.",
        [True],
    )] = False,
) -> dict[str, Any]:
    """MANAGER WRITE: create one new canonical repo-local task card.

    Creation choices (difficulty, work_kind, validation_roles, validation,
    custom_template_escape and every other field) are documented in the field
    hints, one per parameter, including the validation_roles each work_kind
    requires and the suite_vs_base role.

    Replies with a creation receipt (``aiworkhub.task_create_receipt.v1``):
    task_id, created/reconciled/receipt_state, scope_warnings, the
    server-derived validation_roles, risk_tier/origin/signals,
    difficulty/origin, validation_exemption, template_provenance, the
    project_context
    Source Graph query, and card_sha256/card_bytes -- never the card the
    caller just typed. ``echo_card=True`` returns the full CLI envelope with
    the persisted card in ``stdout`` instead. A refusal names every
    violation at once (``violations``) with field, length and limit.
    The live manager session supplies callback provider/origin identity;
    callers cannot route a task into another chat, disable the mandatory
    review callback, or overwrite an existing id.
    ``depends_on`` (optional) names other task_ids in this repo that must
    finish before this card is Plan-DAG ready; omit it for the pre-DAG
    behavior.
    Tasks are uncapped by default. Never infer, estimate, or auto-assign
    ``max_live_tokens`` from task complexity, model, historical usage, or
    cost; supply it only when the owner explicitly requests an exact cap or a
    repository policy pre-registers one (its enforcement rules are in the
    field hint). Process efficiency must come from focused context, bounded
    reads, minimal edits, fewer retries, and useful validation rather than
    from truncating work.
    A writable task's ``required_outputs`` may be empty ONLY when template
    classification matches a contract that declares that default itself
    (e.g. ``implementation_with_tests``/``cross_boundary_bugfix``, whose
    combined production+test scope keeps a deliberate empty default per
    NF-2026-00456) or an explicit, in-scope mandatory list resolves that way.
    Every other writable outcome -- including the audited custom-escape path,
    which has no template contract of its own to fall back on -- requires a
    non-empty ``required_outputs`` (NF-2026-00772); it contains only
    repo-relative file paths or glob patterns covered by ``allowed_writes``.
    Human-readable outcome descriptions belong in ``acceptance``; mixing
    prose into ``required_outputs`` is rejected before a provider run is
    launched.
    ``allow_unchanged_required_outputs`` and ``allow_empty_required_outputs``
    are explicit exceptions, never inferred. ``read_only=True`` is required for
    a task that intentionally declares both ``allowed_writes=[]`` and
    ``required_outputs=[]``; read-only intent is never inferred from missing
    output authority. ``work_kind`` and ``risk_tier`` are explicit, never
    inferred from the title, priority or prose; specialized work_kind values
    require one ``validation_roles`` entry per validation command, and missing
    roles are rejected before launch.
    The ``skill_*`` fields are the card's skill selection vocabulary, drawn
    from closed sets (``aiworkhub_manager_skill_mine`` and
    ``skill_registry.SELECTION_VOCABULARIES`` name them). An unknown token is
    refused at create rather than silently matching nothing.
    Default creation is template-first: generic Python production-plus-test
    cards classify against the frozen registry, and unclassified raw cards
    fail closed unless ``custom_template_escape`` is the audited token.
    """

    refusal = _undeclared_needfix_refusal(title, objective)
    if refusal is not None:
        return refusal
    created = core.create_task(
        task_id=task_id,
        title=title,
        runner=runner,
        topic=topic,
        objective=objective,
        acceptance=acceptance,
        allowed_writes=allowed_writes,
        forbidden=forbidden,
        required_outputs=required_outputs,
        allow_empty_required_outputs=allow_empty_required_outputs,
        allow_unchanged_required_outputs=allow_unchanged_required_outputs,
        validation=validation,
        priority=priority,
        task_type=task_type,
        depends_on=depends_on,
        read_first=read_first,
        immutable_inputs=immutable_inputs,
        read_only=read_only,
        max_live_tokens=max_live_tokens,
        work_kind=work_kind,
        validation_roles=validation_roles,
        risk_tier=risk_tier,
        difficulty=difficulty,
        skill_task_family=skill_task_family,
        skill_stage=skill_stage,
        skill_triggers=skill_triggers,
        skill_applicability=skill_applicability,
        skill_path_scope=skill_path_scope,
        custom_template_escape=custom_template_escape,
        apply_contract_patch=apply_contract_patch,
        # Set only by aiworkhub_task_create_plan's check stage: the same checks, no write.
        **({"validate_only": True} if _TASK_CREATE_VALIDATE_ONLY.get() else {}),
        # Forwarded only when declared, so every existing caller reaches core
        # with exactly the call it made before this field existed.
        **(
            {"wave_goal_binding": wave_goal_binding}
            if wave_goal_binding is not None
            else {}
        ),
        **({"read_roots": read_roots} if read_roots is not None else {}),
        **({"deny_read": deny_read} if deny_read is not None else {}),
        **({"host_commands": host_commands} if host_commands is not None else {}),
        **({"host_sweep": host_sweep} if host_sweep is not None else {}),
        **({"resource_class": resource_class} if resource_class is not None else {}),
        **({"materialize": materialize} if materialize is not None else {}),
        **({"checkout": checkout} if checkout is not None else {}),
        **({"evidence": evidence} if evidence is not None else {}),
        **({"blind": blind} if blind is not False else {}),  # NF-2026-03051
    )
    return _task_create_receipt(created, echo_card=echo_card)


@mcp.tool()
@_serialize_task_lifecycle_write
def aiworkhub_task_amend_pending(
    task_id: str,
    allowed_writes: list[str] | None = None,
    read_first: list[str] | None = None,
    validation: list[str] | None = None,
    validation_roles: list[str] | None = None,
    runner: str | None = None,
    cancel_live_launch: bool = False,
    objective: str | None = None,
    required_outputs: list[str] | None = None,
    checkout: str | None = None,
    materialize: list[str] | None = None,
    read_first_remove: list[str] | None = None,
    deny_read: list[str] | None = None,
) -> dict[str, Any]:
    """MANAGER WRITE: amend a pending card that no request was ever launched for.

    Use this to widen a card's scope or fix its validation before its first
    launch, instead of archiving and re-creating it. ``allowed_writes`` and
    ``read_first`` are ADD-ONLY (deduplicated; the existing entries stay);
    ``validation`` REPLACES the whole list, with ``validation_roles`` aligned
    one-to-one (omitted roles default to generic, which a bugfix/refactor/...
    card's work_kind role gate refuses exactly as aiworkhub_task_create does). Paths and
    commands obey the same rules as aiworkhub_task_create and
    aiworkhub_task_reject_review's amendments, with the same refusal codes.

    Only a never-launched pending card qualifies: a launched, claimed,
    archived or non-pending card is refused with
    ``task_amend_pending_refused:<card_already_launched|card_claimed|
    card_archived|card_not_pending:<state>|task_not_found>``. The amendment is
    recorded as a ``card_amended_pending`` event in the card history (the card
    stays launchable) and the reply carries the new ``card_sha256``.

    ``cancel_live_launch=true`` (NF-2026-02311) is the manager path for a
    claimed/processing auto-rework that cannot pass without the amendment: a
    card refused card_claimed, card_already_launched or
    card_not_pending:processing has its launch_request_id cancelled first
    (reason manager_cancel_for_amend). Only a terminal cancel state proceeds,
    else ``task_amend_pending_refused:cancel_not_terminal:<state>`` with the
    card unchanged; the card then returns to pending/unclaimed with
    ``cancelled_launch`` recorded, the amendment runs in the same call and the
    reply carries ``cancelled_request_id``. An archived card stays refused.

    ``objective`` / ``required_outputs`` (NF-2026-01022) fix a typo in the
    contract itself without archive + re-create under a new id: both REPLACE
    the card's value, the card id and NF links stay unchanged, and the change
    is recorded in the card history. They are accepted ONLY on a pending card
    that was never launched (no launch_request_id, started_at, reject/
    supersede/cancel record or request-bearing history entry); any launch
    history refuses with ``task_amend_pending_refused:amend_contract_after_launch``.
    Every required_outputs entry must be an exact entry of the card's
    allowed_writes (including this call's additions), else
    ``task_amend_pending_refused:required_output_outside_allowed_writes:<path>``.

    Args:
        task_id: Id of the pending, never-launched card to amend.
        allowed_writes: Repo-relative paths or globs to ADD to allowed_writes; omit to leave them.
        read_first: Existing repo files (optional :N or :N-M suffix) to ADD to read_first; omit to leave them.
        validation: Shell-free commands that REPLACE the card's validation list; omit to keep it.
        validation_roles: One role per validation command; only with validation. Omit for generic roles.
        runner: Replacement runner (folded like task_create); refused as runner_reserved:<r> for the manager identity or runner_route_absent:<r> without a workforce route. Reply carries runner_before/runner_after.
        cancel_live_launch: True to cancel a claimed/live launch to a terminal state and return the card to pending before amending; default false keeps every refusal unchanged.
        objective: Replacement objective (task_create's bound); only on a never-launched card, else amend_contract_after_launch. Omit to keep it.
        required_outputs: Replacement required_outputs list, each an exact allowed_writes entry; only on a never-launched card, else amend_contract_after_launch. Omit to keep it.
        checkout: Replacement checkout, "sparse" or "full" (NF-2026-02553); reply carries checkout_before/checkout_after. Omit to keep it.
        materialize: Replacement materialize glob list ([] clears it), validated like task_create. Omit to keep it.
        read_first_remove: Exact read_first entries to REMOVE (NF-2026-02999), reported as read_first_removed; an entry not on the card is refused as read_first_remove_not_on_card:<entry>. Omit to remove none.
        deny_read: Replacement deny_read glob list ([] clears it, NF-2026-00998), validated by task_create's validate_read_surface against the card's read_roots and refused with its exact deny_read_* code and deny_read_hint; reply carries deny_read_before/deny_read_after. Omit to keep it.
    """
    result = manager_card_amend.amend_pending(
        task_id,
        allowed_writes=allowed_writes,
        read_first=read_first,
        validation=validation,
        validation_roles=validation_roles,
        runner=runner,
        cancel_live_launch=bool(cancel_live_launch),
        objective=objective,
        required_outputs=required_outputs,
        checkout=checkout,
        materialize=materialize,
        read_first_remove=read_first_remove,
        deny_read=deny_read,
    )
    if isinstance(result, dict) and result.get("ok"):
        # Best effort: the amendment already committed, so an unreadable
        # re-read reports no digest rather than failing a landed write.
        try:
            card = task_store.get_task(core.repo_root(), str(task_id).strip())
        except Exception:  # noqa: BLE001
            card = None
        if isinstance(card, dict):
            result.update(_card_identity(card))
    return result


@mcp.tool()
@_serialize_task_lifecycle_write
def aiworkhub_task_create_from_template(
    task_id: str,
    title: str,
    runner: str,
    topic: str,
    objective: str,
    acceptance: list[str],
    template_id: str,
    production_paths: list[str] | None = None,
    test_paths: list[str] | None = None,
    mandatory_changed_outputs: list[str] | None = None,
    forbidden: list[str] | None = None,
    allow_empty_required_outputs: list[str] | None = None,
    allow_unchanged_required_outputs: list[str] | None = None,
    priority: str = "normal",
    depends_on: list[str] | None = None,
    immutable_inputs: list[str] | None = None,
    max_live_tokens: int | None = None,
    risk_tier: str | None = None,
    difficulty: str | None = None,
    validation: list[str] | None = None,
    validation_roles: list[str] | None = None,
    skill_task_family: str | None = None,
    skill_stage: str | None = None,
    skill_triggers: list[str] | None = None,
    skill_applicability: list[str] | None = None,
    skill_path_scope: str | None = None,
    echo_card: bool = False,
    wave_goal_binding: dict[str, Any] | None = None,
    blind: bool = False,
) -> dict[str, Any]:
    """MANAGER WRITE: create one task from an authenticated template.

    Replies with the same creation receipt as ``aiworkhub_task_create``
    (``template_provenance`` once, from the persisted card); ``echo_card=True``
    returns the full CLI envelope with the card in ``stdout``.
    Callers supply routing fields, task text/acceptance, a template ID, and
    explicit production/test paths. Generated ``allowed_writes``,
    ``required_outputs``, ``read_first``, ``read_only``, ``task_type``,
    ``work_kind`` are taken from template expansion. Validation commands and
    their one-to-one roles may be overridden together; when both are omitted,
    the generated defaults are preserved. Malformed, stale, or forged template
    IDs, unsafe paths, and incomplete validation overrides fail closed before
    ``create_task``. Provenance authenticates the final expanded contract.
    The ``skill_*`` fields are the card's skill selection vocabulary, drawn
    from the same closed sets ``core.create_task`` validates against
    (``skill_registry.SELECTION_VOCABULARIES``); an unknown token is refused
    at create rather than silently matching nothing. They are card fields,
    not path fields: they never enter ``allowed_writes`` or
    ``required_outputs``, so declaring one can never make an output
    mandatory. ``skill_task_family`` defaults to the family the template
    itself declares (``task_templates.skill_task_family`` of its declared
    work kind), and an explicit value overrides that default;
    ``skill_stage``, ``skill_triggers`` and ``skill_applicability`` describe
    the occasion rather than the template genre, so no template can supply
    them and a card that omits them selects no skill at all.
    ``wave_goal_binding`` (optional) is exactly ``{roadmap_id, goal_id,
    predecessor_task_id}`` and is forwarded to ``core.create_task`` unchanged,
    exactly as ``aiworkhub_task_create`` does; it is never inferred from the
    template, title or prose, and core refuses a malformed binding.
    ``difficulty`` (optional) is ``bounded``, ``standard`` or ``complex`` and
    is forwarded to ``core.create_task`` unchanged; core alone validates it.
    It only selects the worker's reasoning effort and is never inferred from
    the template, title or prose: omitted means undeclared.

    Args:
        task_id: Unique card id: up to 256 characters of letters, digits, '_', '.', ':' or '-', starting with a letter or digit. An existing id is never overwritten.
        title: Short card title, 1-300 characters.
        runner: Worker execution identity from aiworkhub_manager_workforce_rank launch_contract.runner; up to 128 characters, same character set as task_id. The value codex is reserved for the manager and rejected for worker cards.
        topic: Topic that groups related cards: up to 128 characters, same character set as task_id.
        objective: What the worker must achieve, 1-4000 characters. Naming a forbidden path here is refused as a contradiction.
        acceptance: Acceptance criteria the finished work is reviewed against: 1-128 entries of up to 1000 characters each. Required.
        template_id: Template id from aiworkhub_task_template_list: the short name or the full id ending in the definition digest. Malformed, stale or forged ids are refused.
        production_paths: Exact repo-relative production file paths the card may write, up to 128, no globs or duplicates. Whether they are required or refused depends on the template; expanded into allowed_writes.
        test_paths: Exact repo-relative test file paths the card may write, up to 128, no globs or duplicates and none shared with production_paths. Whether they are required or refused depends on the template.
        mandatory_changed_outputs: Exact paths from production_paths and test_paths that must change. An explicit list, even an empty one, replaces the template default; a path outside that scope is refused.
        forbidden: Repo-relative paths or globs the worker must not touch, up to 128. Forbidden paths are never written AND never readable by the worker's read tools; they do not change which files are on disk. For inputs the worker must read but not change, use immutable_inputs: a forbidden glob over read_first, immutable_inputs, materialize or a validation file operand still creates the card and returns forbidden_overlaps_declared_input:<field>:<path> in forbidden_overlap_warnings. A card whose writes, outputs, objective or validation overlap one is refused. Omit for none.
        allow_empty_required_outputs: Exact repo-relative paths (no globs) of required outputs that may deliberately end up zero bytes, each covered by required_outputs and allowed_writes. Never inferred.
        allow_unchanged_required_outputs: Exact repo-relative paths (no globs) of required outputs that may stay byte-identical to both launch baselines, each listed exactly in required_outputs and allowed_writes. Never inferred.
        priority: Scheduling priority: low, normal (default), high or critical. Case and surrounding space are normalized.
        depends_on: Other task_ids in this repo that must finish before this card is Plan-DAG ready. Omit for no dependencies.
        immutable_inputs: Existing repo-relative files the worker may read but must not change. Omit for none.
        max_live_tokens: Exact live-token cap (1-100000000), only when the owner explicitly requests one. Omit for uncapped; never estimate or infer a cap.
        risk_tier: Optional risk-tier floor: low, medium, high or critical. The observed write scope may raise it but never lower it. Omit to derive it from the scope.
        difficulty: Accepted difficulty values: bounded, standard, complex. Optional; omitted remains undeclared, never inferred. Case and surrounding space are normalized by core.
        validation: Shell-free executable commands, one per entry; no environment assignments, pipes, redirects, or command chaining. Give together with validation_roles; omit both to keep the template's generated commands.
        validation_roles: Accepted validation_roles: generic, reproduction, regression, parity, baseline, delta, negative_fixture, schema, distribution, suite_vs_base. One role per validation command, given together with validation; omit both to keep the generated roles. suite_vs_base: a pytest command that passes when every failing test also fails on the candidate's base.
        skill_task_family: Skill family: analysis, bugfix, data_ml, docs, implementation, performance, refactor, replay, security or test; an unknown token is refused. Defaults to the family the template declares; an explicit value overrides it.
        skill_stage: Worker workflow stage to select skills for: orientation, implementation, validation, review or rework (not the card status); an unknown token is refused. Not derivable: omitting skill_stage, skill_triggers and skill_applicability selects no skill.
        skill_triggers: Observable conditions that make a skill relevant, from a closed vocabulary (e.g. code_change, public_api, security_sensitive, concurrency); at most 16, an unknown token is refused. Not derivable.
        skill_applicability: Surface kinds a skill applies to, from a closed vocabulary (e.g. quality_gate, public_api_surface, security_surface, storage_schema_surface); at most 16, an unknown token is refused. Not derivable.
        skill_path_scope: Repo-relative path or symbol that scopes skill selection; absolute paths and '..' are refused. Derivable from the write set, so it may be omitted.
        echo_card: Set true to return the full CLI envelope with the persisted card in stdout instead of the compact creation receipt. Default false.
        wave_goal_binding: Exactly {roadmap_id, goal_id, predecessor_task_id}: makes this card the active wave goal's current task in place of the predecessor. Never inferred; a malformed binding is refused. Omit for none.
        blind: true writes project_context.blind on the card: the worker sees only its contract (no injected context, no AI memory/KB/session reads). A non-boolean is refused with project_context.blind_must_be_bool. Default false.
    """
    try:
        # The language-neutral template has no generated validation: its
        # expansion IS the caller's commands (NF-2026-01806), so they must reach
        # it rather than only the override below. Built-ins still refuse them.
        caller_validated = (
            task_templates.resolve_template(template_id).name
            == task_templates.CALLER_VALIDATION_TEMPLATE_NAME
        )
        card = task_templates.expand_template(
            template_id,
            production_paths=production_paths,
            test_paths=test_paths,
            mandatory_changed_outputs=mandatory_changed_outputs,
            title=title,
            objective=objective,
            repo_root=core.repo_root(),  # NF-2026-03075: JS runner from package.json
            **({"validation": validation} if caller_validated else {}),
        )
        override_requested = validation is not None or validation_roles is not None
        if override_requested:
            if validation is None or validation_roles is None:
                raise task_templates.TaskTemplateError(
                    "validation_override_pair_required"
                )
            task_templates.validate_custom_validation_roles(
                validation, validation_roles
            )
            validation, validation_roles = task_templates.with_package_gate(
                card, validation, validation_roles
            )
            _work_kind, normalized_roles = (
                quality_evidence.normalize_behavioral_contract(
                    card["work_kind"], validation, validation_roles
                )
            )
            card = {
                **card,
                "validation": list(validation),
                "validation_roles": normalized_roles,
            }
        else:
            quality_evidence.normalize_behavioral_contract(
                card["work_kind"],
                quality_evidence.behavioral_contract_rows(card),  # NF-2026-03072
                card["validation_roles"],
            )
        provenance = task_templates.template_provenance_payload(
            card, classification_reason="explicit_template"
        )
    except task_templates.TaskTemplateError as exc:
        return {
            "ok": False,
            "returncode": 2,
            "command": [],
            "stdout": "",
            "stderr": str(exc),
        }
    except ValueError as exc:
        return {
            "ok": False,
            "returncode": 2,
            "command": [],
            "stdout": "",
            "stderr": str(exc),
            "allowed_work_kinds": list(quality_evidence.WORK_KINDS),
            "allowed_validation_roles": list(quality_evidence.VALIDATION_ROLES),
        }
    refusal = _undeclared_needfix_refusal(card["title"], card["objective"])
    if refusal is not None:
        return refusal
    created = core.create_task(
        task_id=task_id,
        title=card["title"],
        runner=runner,
        topic=topic,
        objective=card["objective"],
        acceptance=acceptance,
        allowed_writes=card["allowed_writes"],
        forbidden=forbidden,
        required_outputs=card["required_outputs"],
        allow_empty_required_outputs=allow_empty_required_outputs,
        allow_unchanged_required_outputs=allow_unchanged_required_outputs,
        validation=card["validation"],
        priority=priority,
        task_type=card["task_type"],
        depends_on=depends_on,
        read_first=card["read_first"],
        immutable_inputs=immutable_inputs,
        read_only=card["read_only"],
        max_live_tokens=max_live_tokens,
        work_kind=card["work_kind"],
        validation_roles=card["validation_roles"],
        risk_tier=risk_tier,
        difficulty=difficulty,
        # The template's DECLARED work kind already names a real skill family
        # (``expand_template`` resolves it before ``work_kind`` is flattened to
        # the behavioral-contract vocabulary), so a card created from a template
        # inherits that family and only has to declare it when overriding. It is
        # a default, never a floor: an explicit value wins.
        skill_task_family=(
            skill_task_family
            if skill_task_family is not None and str(skill_task_family).strip()
            else (card.get("skill_task_family") or None)
        ),
        skill_stage=skill_stage,
        skill_triggers=skill_triggers,
        skill_applicability=skill_applicability,
        skill_path_scope=skill_path_scope,
        template_provenance=provenance,
        # Forwarded unchanged and only when declared, so every existing
        # template caller reaches core with exactly the call it made before
        # this field existed; core alone validates the binding.
        **(
            {"wave_goal_binding": wave_goal_binding}
            if wave_goal_binding is not None
            else {}
        ),
        **({"blind": blind} if blind is not False else {}),  # NF-2026-03051
        # NF-2026-03068: the Windows-host Dart/Flutter expansion carries its rows
        # as host_commands; a validation override replaces that layout.
        **(
            {"host_commands": card["host_commands"]}
            if card.get("host_commands") and not override_requested
            else {}
        ),
    )
    original_title_length = (
        task_templates.clip_title(title.strip())[1] if isinstance(title, str) else None
    )
    if original_title_length is not None and isinstance(created, dict) and created.get("ok"):
        created = {
            **created,
            "warnings": [{
                "code": "title_truncated",
                "original_length": original_title_length,
                "limit": task_templates.MAX_TITLE_LENGTH,
            }],
        }
    if echo_card:
        return {
            **created,
            "template_provenance": provenance,
        }
    return _task_create_receipt(created, echo_card=False, template_provenance=provenance)


def _task_template_discovery_payload(
    spec: task_templates.TaskTemplateSpec,
) -> dict[str, Any]:
    """Return the public, deterministic discovery shape for one template."""

    full_id = task_templates.template_full_id(spec.name)
    caller_validated = spec.name == task_templates.CALLER_VALIDATION_TEMPLATE_NAME
    return {
        "name": spec.name,
        "full_id": full_id,
        "definition_digest": full_id.rsplit(":", 1)[1],
        "title": spec.title,
        "objective": spec.objective,
        "task_type": spec.task_type,
        "work_kind": spec.work_kind,
        "read_only": spec.read_only,
        "production_path_policy": {
            "required": spec.production_path_policy.required,
            "allowed": spec.production_path_policy.allowed,
        },
        "test_path_policy": {
            "required": spec.test_path_policy.required,
            "allowed": spec.test_path_policy.allowed,
        },
        "read_first_fields": list(spec.read_first_fields),
        "generates_pytest": spec.generates_pytest,
        "generates_lint": spec.generates_lint,
        "generates_diff_check": spec.generates_diff_check,
        # Only the caller-validated template is language-neutral; every
        # built-in derives its own Python/Node validation.
        "language_neutral": caller_validated,
        "validation_source": "caller" if caller_validated else "template",
    }


@mcp.tool()
def aiworkhub_task_template_list() -> dict[str, Any]:
    """MANAGER READ: list the bounded repository-bound template registry.

    The seven built-ins are followed by one extra ``custom_validation`` entry
    (``language_neutral``, ``validation_source="caller"``) for repositories
    in any language, e.g. C++ with MSBuild and CTest commands.
    """

    return {
        "ok": True,
        "schema_id": "aiworkhub.task_template_list.v1",
        "repository": core.repository_current(),
        "registry_version": task_templates.REGISTRY_VERSION,
        "templates": [
            _task_template_discovery_payload(
                task_templates.resolve_template(template_id)
            )
            for template_id in (
                *task_templates.TEMPLATE_IDS,
                task_templates.CALLER_VALIDATION_TEMPLATE_NAME,
            )
        ],
    }


@mcp.tool()
def aiworkhub_task_template_show(template_id: str) -> dict[str, Any]:
    """MANAGER READ: show one exact short or full template ID, fail closed.

    Args:
        template_id: Exact short template name, or the current full id (ending in the definition digest), as listed by aiworkhub_task_template_list; anything else is refused.
    """

    repository = core.repository_current()
    try:
        template = _task_template_discovery_payload(
            task_templates.resolve_template(template_id)
        )
    except task_templates.TaskTemplateError as exc:
        return {
            "ok": False,
            "schema_id": "aiworkhub.task_template_show.v1",
            "repository": repository,
            "registry_version": task_templates.REGISTRY_VERSION,
            "reason": str(exc),
        }
    return {
        "ok": True,
        "schema_id": "aiworkhub.task_template_show.v1",
        "repository": repository,
        "registry_version": task_templates.REGISTRY_VERSION,
        "template": template,
        "creation_guidance": {
            "selection": (
                "Discover with aiworkhub_task_template_list, then pass the "
                "exact short name or current full_id to "
                "aiworkhub_task_create_from_template."
            ),
            "scope": (
                "production_paths and test_paths expand allowed_writes and "
                "read_first; by themselves they are not mandatory changed "
                "outputs. When mandatory_changed_outputs is omitted the "
                "template default applies: bugfix_with_regression requires "
                "the whole write set (tests included), test_only the test "
                "paths, docs_change the production paths, custom_validation "
                "the whole write set, and every other template nothing. Pass "
                "mandatory_changed_outputs explicitly to narrow it."
            ),
            "validation": (
                "custom_validation is language-neutral and generates no "
                "validation: pass validation and validation_roles together, "
                "one generic role per command. C++ example, an MSBuild build "
                "then a CTest run: validation=[\"msbuild Server.sln "
                "/p:Configuration=Debug\", \"ctest --test-dir build -C Debug\"], "
                "validation_roles=[\"generic\", \"generic\"]."
                if template["language_neutral"]
                else "The template deterministically generates validation "
                "commands and their behavioral roles."
            ),
            "token_budget": (
                "Tasks are uncapped by default; set max_live_tokens only from "
                "an explicit owner cap or registered repository policy."
            ),
            "exception": (
                "Only raw unclassified task creation may use the audited "
                f"escape token {task_templates.AUDITED_CUSTOM_ESCAPE}."
            ),
        },
    }


def _compact_task_plan_snapshot(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Project a full Plan-DAG snapshot through the canonical summariser.

    The projection is owned by ``task_plan.summarize_task_plan_snapshot`` so the
    MCP surface can never drift from the pure-plan field list.  A private field
    list here previously dropped every write-scope collision field
    (``global_collision_*``/``card_collision_*``), so the default receipt could
    report a card ready and collision-free while ``full=true`` reported it in a
    global collision -- the exact failure this tool exists to prevent, since a
    manager reads the default receipt before launching cards in parallel.

    ``omitted_fields`` is derived from the difference between the full snapshot
    and this projection, so it always names every field actually dropped instead
    of a hand-maintained literal that silently under-declares.  In particular a
    dropped ``dependency_resolution_errors`` (the archived-dependency-not-
    superseded reason) can no longer hide behind an empty ``invalid_depends_on``.
    """

    summary = task_plan.summarize_task_plan_snapshot(snapshot)
    summary["omitted_fields"] = sorted(
        key for key in snapshot if key not in summary
    )
    return summary


@mcp.tool()
def aiworkhub_task_plan_snapshot(full: bool = False) -> dict[str, Any]:
    """READ-ONLY: bounded Plan-DAG summary, or the complete DAG with ``full``.

    Use this for the dependency DAG across cards; use aiworkhub_task_list for a
    flat card list by status.

    Default mode reports actionable lifecycle, ready work, blockers,
    write-scope overlaps, orphaned processing and DAG validity without
    repeating every finished card's dependency history.  Use ``full=true``
    for exact historical dependency/layer inspection.  This tool never claims
    work; the write-gated claim tool and its read-only preview remain the
    claim surfaces.

    Args:
        full: Set true to return the complete Plan-DAG for exact historical dependency and layer inspection; default false returns the bounded summary.
    """

    snapshot = core.task_plan_snapshot()
    if full:
        return {
            **snapshot,
            "snapshot_mode": "full",
            "full_snapshot_available": True,
        }
    return _compact_task_plan_snapshot(snapshot)


@mcp.tool()
def aiworkhub_task_health() -> dict[str, Any]:
    """Check parent AIWorkHub task queue health and write-gate state.
    Use for the task queue and write gate only; use aiworkhub_doctor_diagnose for a cross-subsystem verdict."""

    result = core.health()
    result["server_version"] = __version__
    # A queue that accepts writes but never finalizes exited workers is not
    # healthy, and until now nothing on this surface could tell the two apart:
    # the reconciler's state lived in one process's memory. Report the durable
    # scan record so "cards are stuck" has an answer instead of a guess.
    try:
        result["reconciler"] = task_reconciler.reconciler_health(core.repo_root())
    except Exception as exc:  # noqa: BLE001 -- health must never fail closed
        result["reconciler"] = {
            "ok": False,
            "last_error": f"reconciler_health_unavailable:{type(exc).__name__}",
        }
    # Committing a lesson after an accept or a reject is a manager duty with no
    # gate: nothing fails when it is skipped and nothing said so. Measured the
    # day the loop first closed: 2 lessons against 198 decided cards. Report it
    # where the manager already looks, so the duty stops being invisible.
    try:
        result["learning_coverage"] = learning_commit_store.coverage(core.repo_root())
    except Exception as exc:  # noqa: BLE001 -- health must never fail closed
        result["learning_coverage"] = {
            "ok": False,
            "last_error": f"learning_coverage_unavailable:{type(exc).__name__}",
        }
    # NF-2026-02496: finalize_failed cards blocked on infrastructure, and the
    # exact retry call for each one a resolved NeedFix in this runtime clears.
    try:
        from . import infra_blocked

        result["infra_blocked"] = infra_blocked.retry_now_for(core.repo_root())
    except Exception as exc:  # noqa: BLE001 -- health must never fail closed
        result["infra_blocked"] = {
            "ok": False,
            "last_error": f"infra_blocked_unavailable:{type(exc).__name__}",
        }
    return result


def _with_infra_retry_now(reply: Any) -> Any:
    """Attach ``retry_now`` to a callback-wait reply when a card is retryable (NF-2026-02496).

    Rides the reply's ``liveness`` object when it has one, else the top level;
    nothing is added while nothing is retryable, and a failed read never
    breaks the wait it rides on.  The handles are repository-wide, so they ride
    only a successful wait of a VERIFIED route: a refused reply (``ok`` not
    true) and the unverified read-only watch (``ok: True`` but
    ``mode == READ_ONLY_WATCH_MODE``) come back unchanged, before any store is
    read.
    """

    if not isinstance(reply, dict) or reply.get("ok") is not True:
        return reply
    try:
        from . import infra_blocked
        from .callback_watch import READ_ONLY_WATCH_MODE

        if reply.get("mode") == READ_ONLY_WATCH_MODE:
            return reply
        section = infra_blocked.retry_now_for(core.repo_root())
        retry_now = section.get("retry_now") or []
    except Exception:  # noqa: BLE001 -- the wait reply stays authoritative
        return reply
    if retry_now:
        liveness = reply.get("liveness")
        (liveness if isinstance(liveness, dict) else reply)["retry_now"] = retry_now
    return reply


@mcp.tool()
def aiworkhub_task_review_queue() -> dict[str, Any]:
    """Deprecated alias (NF-2026-00977, remove in 0.14.0): list tasks waiting for Codex review.

    The review-queue question is owned by aiworkhub_completion_inbox, whose
    review_queue facet lists the same cards beside failures and stale work; use
    aiworkhub_review_packet for one candidate's full review evidence. This name
    stays callable by exact name, unlisted on the manager profile, and its reply
    is unchanged."""

    return core.review_queue()


@mcp.tool()
def aiworkhub_task_list(status: str = "pending", topic: str | None = None, limit: int = 80) -> dict[str, Any]:
    """List task cards by status and optional topic.

    Use this for a flat card list by status; use aiworkhub_task_show for one card
    in full or aiworkhub_task_plan_snapshot for the dependency DAG.

    Args:
        status: Status to list, e.g. pending, processing, blocked, done or all for every status; default pending.
        topic: Only list cards with exactly this topic; omit for all topics.
        limit: Maximum number of cards to list, most recently updated first; default 80, values below 1 are treated as 1.
    """

    return core.list_tasks(status=status, topic=topic, limit=limit)


@mcp.tool()
def aiworkhub_task_show(
    task_id: str, full: bool = False, detail: CardDetail = "brief", cursor: str = ""
) -> dict[str, Any]:
    """Show a single task card by task_id.

    Use this for one card by task_id; use aiworkhub_task_list to find cards or
    aiworkhub_agent_task_status for a launched request's live state.

    ``detail="brief"`` (default) keeps the card's lifecycle facts only (status,
    substatus, title, runner, topic, current/last request ids and the
    terminal_review verdict and blocker) plus the identity fields. Measured over
    21 days the former summary default averaged 11,255 B/call (424 calls, 96%
    the stdout card string). A red card still returns its validation_failed_packet.

    ``detail="summary"``: retained baseline hash maps (tree, workspace and
    parent baselines) are folded to entry count plus sha256, and the evidence
    blobs (terminal_review.evidence.{validation, quality_gate, quality_review,
    quality_review_receipt, worker_mcp_gate, workspace} and
    accept_evidence.{validation, quality_gate}) are folded to
    {summarized, bytes, sha256, verdict/status, failed_count, first_failure}.
    ``terminal_failure`` and ``rework_predecessor`` are folded to the facts a
    reviewer reads (substatus/reason/category/first_error and
    task_id/request_id/outcome/reason); ``template_provenance.expanded_contract``
    is folded to identity only. ``detail="evidence"`` keeps all of the above
    exact (baselines still folded); ``detail="full"`` or ``full=True`` returns
    the exact stored card. Summary/evidence renders are compact JSON; ``full``
    keeps the indented one.

    The manager-authored bodies (``review_feedback``, ``recovery_feedback``,
    ``history``) fold to identity plus their counts in the summary render, and
    every summary/evidence reply carries ``card_sha256``/``card_bytes`` plus
    ``review_findings_count`` when the card records reviewer reports: measured
    avg 11.5 KB/call over 31 calls (NF-2026-01447).

    ``detail="evidence"`` is bounded (NF-2026-02256): when the card's compact
    JSON exceeds ``evidence_paging.EVIDENCE_PAGE_CAP_BYTES`` (64 KB) ``stdout``
    holds the leading card keys that fit and the reply carries
    ``evidence_truncated``, ``evidence_total_bytes``, ``evidence_sha256`` and
    ``continuation_cursor``; pass that cursor back to read the next page. A
    cursor for a card that changed since refuses with ``evidence_cursor_stale``.

    Args:
        task_id: Id of the task card to show.
        full: Set true to return the exact stored card, the same as detail=full; default false.
        detail: How much of the card to return: brief (default, lifecycle facts only; a red card returns its validation_failed_packet), summary (baselines and evidence folded), evidence (evidence kept exact, baselines still folded, paged at 64 KB) or full (the exact stored card).
        cursor: continuation_cursor from a previous detail=evidence reply, to read the next evidence page; default empty (first page).
    """

    refusal = _detail_refusal(detail, _CARD_DETAIL_MODES)
    if refusal is not None:
        return refusal
    if cursor and (full or detail != "evidence"):
        return evidence_paging.cursor_detail_refusal("full" if full else detail)
    if full or detail == "full":
        # NF-2026-02093: exact while it fits the byte budget, else folded + spilled.
        return mcp_summary_folds.bound_full_task_reply(
            core.show_task(task_id, full=True), repo=core.repo_root()
        )
    result = core.show_task(task_id, full=False)
    card = _envelope_card(result)
    if card is None:
        return result
    identity = _card_identity(card)
    findings = _review_findings_count(card)
    # NF-2026-02241: from the unfolded card, before any render folds it.
    review_state = _card_review_state(card)
    packet = None
    if detail in ("summary", "brief"):
        packet = validation_failed_packet.build_packet(card, repo_root=core.repo_root())
        card = core.summarize_evidence(card)
        card = mcp_summary_folds.fold_task_card_facts(card)
        card = _fold_card_manager_bodies(card)
        if detail == "brief":
            card = mcp_summary_folds.brief_task_card(card)
    elif detail == "evidence":
        card = mcp_summary_folds.dedupe_repeated_subtrees(card)
        # NF-2026-02256: bound the evidence render; the cursor pages the rest.
        paged = evidence_paging.page_evidence(
            card,
            tool="aiworkhub_task_show",
            task_id=str(task_id),
            card_sha256=identity["card_sha256"],
            cursor=cursor,
        )
        if not paged.get("ok"):
            return paged
        card = paged["document"]
    rendered = dict(result)
    if packet is not None:
        rendered["stdout"] = validation_failed_packet.canonical_json(packet)
        rendered["detail"] = "validation_failed_packet"
    else:
        rendered["stdout"] = json.dumps(card, ensure_ascii=False, default=str, separators=(",", ":"))
        rendered["detail"] = detail
    rendered.update(identity)
    rendered.update(review_state)
    if findings is not None:
        rendered["review_findings_count"] = findings
    requests = {
        "evidence": {"tool": "aiworkhub_task_show", "task_id": task_id, "detail": "evidence"},
        "full": {"tool": "aiworkhub_task_show", "task_id": task_id, "detail": "full"},
    }
    if detail == "brief":
        requests = {
            "summary": {"tool": "aiworkhub_task_show", "task_id": task_id, "detail": "summary"},
            **requests,
        }
    if detail == "evidence":
        rendered.update(paged["meta"])
        if paged["meta"].get("continuation_cursor"):
            requests["evidence_next"] = {**requests["evidence"], "cursor": paged["meta"]["continuation_cursor"]}
    rendered["detail_request"] = requests
    return rendered


@mcp.tool()
def aiworkhub_task_pending_for_runner(runner: str, topic: str | None = None) -> dict[str, Any]:
    """Return pending cards for a specific runner as raw output plus parsed JSONL rows.

    Args:
        runner: Runner whose pending cards are returned, e.g. claude or codex.
        topic: Only return cards with this topic; omit for all topics.
    """

    return core.pending_for_runner(runner=runner, topic=topic)


@_write_gated_tool()
@_serialize_task_lifecycle_write
def aiworkhub_task_auto_pickup(runner: str, topic: str | None = None) -> dict[str, Any]:
    """Write-gated: claim and start the next task for a runner.

    The core claim function's public schema has no ``task_id`` parameter, so a
    card-scoped one-off runner/topic (an identity not on the static
    ``core.RUNNER_TOPIC_ALLOWLIST``, authorized only to claim the exact
    pending card that already names it -- see
    ``core._check_card_scoped_write_authority``) always failed
    ``card_scoped_task_id_required`` here, even though claim-start is
    already the intended, narrower authority for exactly this identity and
    a caller with only ``(runner, topic)`` structurally cannot supply the
    missing ``task_id`` to satisfy it. When (and only when) that exact
    denial reason comes back, this resolves the single eligible pending
    task_id itself -- the same read-only candidate ``aiworkhub_task_auto_pickup_dryrun``
    already reports -- and claims it through claim-start, the authority path
    this identity already qualifies for. No runner/topic allowlist, batch
    guard, or write gate is loosened: an ineligible identity still gets
    ``card_scoped_task_id_required`` (now with zero eligible candidates) or
    whatever card-scoped denial claim-start already returns.

    Args:
        runner: Runner that claims the task, e.g. claude or codex.
        topic: Topic to restrict the claim to; omit for no topic filter.
    """

    result = core.auto_pickup(runner=runner, topic=topic)
    if result.get("ok") or "card_scoped_task_id_required" not in str(result.get("stderr") or ""):
        return result
    if topic is None:
        return result
    dryrun = core.auto_pickup_dryrun(runner=runner, topic=topic)
    candidate_task_id = str(dryrun.get("would_claim_task_id") or "")
    if not candidate_task_id:
        return result
    return task_engine.claim_start_exact(core.repo_root(), candidate_task_id, runner, topic)


@mcp.tool()
def aiworkhub_task_auto_pickup_dryrun(runner: str, topic: str | None = None) -> dict[str, Any]:
    """READ-ONLY: preview which task the write-gated claim WOULD take for a runner/topic.

    Reports the candidate task_id, a compact card, and runner/topic filtering
    counts WITHOUT mutating the parent queue and WITHOUT touching the write gate.
    Never invokes the write-gated auto-pickup command; uses only the read-only
    `export` path. The real write-gated claim tool stays behind
    AIWORKHUB_ALLOW_WRITES; this preview provides no alternate write path
    and cannot bypass that gate.

    Args:
        runner: Runner the preview is for, e.g. claude or codex.
        topic: Topic to restrict the preview to; omit for no topic filter.
    """

    return core.auto_pickup_dryrun(runner=runner, topic=topic)


@_write_gated_tool()
@_serialize_task_lifecycle_write
def aiworkhub_task_mark_review(task_id: str) -> dict[str, Any]:
    """Write-gated: mark a worker task as ready for Codex review.

    Args:
        task_id: Id of the worker task card to mark as ready for review.
    """

    return core.mark_review(task_id=task_id)


@_write_gated_tool()
@_serialize_task_lifecycle_write
def aiworkhub_task_mark_done(task_id: str, include_card: CardInclude = "none") -> dict[str, Any]:
    """Write-gated: finalize a reviewed task as done.

    Replies with a receipt (``aiworkhub.mark_done_receipt.v1``): task_id,
    status, card_sha256/card_bytes plus the server-derived
    source_graph_refresh, dependency_autolaunch and workspace_retention
    facts. ``include_card`` = none (default) | summary (baselines and
    evidence folded) | full (the exact post-transition card).

    Args:
        task_id: Id of the reviewed task card to finalize as done.
        include_card: Card view to attach to the receipt: none (default), summary (baselines and evidence folded) or full (the exact post-transition card).
    """

    refusal = _include_card_refusal(include_card)
    if refusal is not None:
        return refusal
    return _with_runtime_generation(
        _lifecycle_receipt(
            core.mark_done(task_id=task_id),
            schema_id="aiworkhub.mark_done_receipt.v1",
            task_id=task_id,
            include_card=include_card,
        )
    )


def _dependency_autolaunch_launch(
    task_id: str, runner: str, topic: str, request_id: str
) -> dict[str, Any]:
    """NF-2026-01780: dependency autolaunch's ``LaunchFn`` over the real spawn.

    The same claim + spawn ``aiworkhub_agent_launch_task`` runs, under the
    card's runner and topic.  ``request_id`` names the reconcile attempt only:
    the launcher mints and reports the worker's own.  Behind the closed launch
    gate nothing is claimed or spawned and the child is held as a denial.
    """
    del request_id
    if not process_launcher.launch_gates_open():
        return {"ok": False, "stderr": "dual_gate_closed: require AIWORKHUB_ALLOW_LAUNCH=1 and AIWORKHUB_ALLOW_WRITES=1"}
    try:
        result = process_launcher.default_manager().launch(task_id=task_id, runner=runner, topic=topic)
    except Exception as exc:  # noqa: BLE001 -- one bad spawn must not abort mark_done or the pass
        return {"ok": False, "stderr": f"launch_raised:{type(exc).__name__}"}
    return dependency_autolaunch.spawn_receipt(result)


@mcp.tool()
@_serialize_task_lifecycle_write
def aiworkhub_task_dependency_autolaunch_reconcile(capacity: int | None = None) -> dict[str, Any]:
    """MANAGER WRITE: bounded startup reconciliation for dependency-ready children.

    Args:
        capacity: Maximum number of dependency-ready children to launch in this pass; the rest are delayed with reason capacity. Omit for no limit.
    """

    if not core.writes_allowed():
        return {"ok": False, "error": "write_gate_closed"}
    return dependency_autolaunch.reconcile_startup(
        core.repo_root(), _dependency_autolaunch_launch, capacity=capacity
    )


@mcp.tool()
@_serialize_reject_then_relaunch
def aiworkhub_task_reject_review(
    task_id: str,
    reason: str,
    to: str = "pending",
    residual_identities: list[dict[str, str]] | None = None,
    predecessor_request_id: str | None = None,
    failure_category: InfrastructureFailureCategory | None = None,
    validation_amendment: list[str] | None = None,
    allowed_writes_amendment: list[str] | None = None,
    read_first_amendment: list[str] | None = None,
    validation_amendment_mode: str = "append",
    validation_roles_amendment: list[str] | None = None,
    include_card: CardInclude = "none",
    lesson_candidate: str | None = None,
    promote_ai_memory: bool = False,
    extra_evidence_ids: list[str] | None = None,
    no_new_lesson_reason: str | None = None,
    request_id: str | None = None,
    relaunch: bool = False,
    relaunch_adapter_id: str = "",
    validation_only: bool = False,
    immutable_inputs_amendment: list[str] | None = None,
    host_commands_amendment: list[list[str]] | None = None,
) -> dict[str, Any]:
    """Write-gated Codex action: reject a reviewed task with exact feedback and
    an explicit disposition. ``to`` = pending (rework, default) | blocked |
    archived | superseded -- so a task whose real next step is a dependency-
    gated replacement is not silently requeued to pending.

    ``predecessor_request_id`` selects an exact retained review request as
    the rework workspace authority.  Omitted (None) defaults to the current
    review request.  An empty string fails closed.

    ``failure_category`` is a verified-manager escape hatch for a mechanical
    review failure, accepted only from the closed infrastructure taxonomy, so it
    cannot relabel candidate code. ``allowed_writes_amendment``,
    ``read_first_amendment``, ``immutable_inputs_amendment`` (NF-2026-02528) and
    ``host_commands_amendment`` amend the card and are accepted only with
    ``to=pending``; their rules are in their parameter entries.

    ``reason`` is capped at 8000 UTF-8 bytes after strip; over it the call is
    refused with ``reject_reason_too_large:<bytes>><cap>`` and nothing changes.

    Replies with a receipt (``aiworkhub.reject_review_receipt.v1``): task_id,
    to, status, request_id, claim_epoch, prior_episode, failure_category,
    reason_identity (sha256 + bytes, never the text), predecessor changed-path
    and residual counts, rework_delta_recovery, reviewer_finalization,
    learning_commit_owed, card_sha256/card_bytes. The reason and the argv are
    never echoed; ``include_card`` = none (default) | summary | full.

    A base_drift or validation_environment reject -- or any ``to=pending``
    reject with ``validation_only`` true (NF-2026-01107) -- also starts one
    provider-free replay of the retained candidate and adds
    ``automatic_validation_replay`` {attempted, succeeded, reason, request_id};
    a replay that cannot start leaves the reject and the card as they were, and
    no other reject has the key.
    A validation_environment replay runs at most once per candidate and failure
    signature: a repeat is skipped with ``attempted`` false and reason
    ``environment_failure_repeated:validation_environment``.  After the replay
    the receipt's status/worker_status/card identity are re-read from the live
    card (the same view as aiworkhub_task_show); the status the reject itself
    left is kept under ``status_at_reject`` when it differs.

    ``lesson_candidate`` / ``no_new_lesson_reason`` -- both unset by default, and
    the reply is then exactly as before -- close this decision's learning out in
    the same call, AFTER the reject landed, and never undo the reject (see those
    parameters' entries). ``relaunch`` (default false, and the reply is then
    unchanged) launches the card's retry after the reject landed and returns the
    launch reply under ``relaunch``; the reject-depth-cap continuation, the
    ``continued_capped`` reply and ``continuation_next`` are in its entry.

    Args:
        task_id: Id of the reviewed task card to reject.
        reason: Exact feedback for the rework, at most 8000 UTF-8 bytes after trimming (longer is refused with reject_reason_too_large); it is never echoed back.
        to: Disposition after the reject: pending (rework, default), blocked, archived or superseded; anything else is refused as an invalid reject-review disposition.
        residual_identities: Residual artifact items that remain in scope for the rework, 1-256 objects like {"path": "data/residual.json", "pointer": "/rows/7"} (path = repo-relative file inside the card's allowed_writes, pointer = JSON pointer starting with /); only with to=pending.
        predecessor_request_id: Exact retained review request to use as the rework workspace authority; omit to use the current review request. An empty string fails closed.
        failure_category: A verified-manager escape hatch for a mechanical review failure, from the closed infrastructure taxonomy only, so it cannot relabel candidate code: the infrastructure cause when the review machinery failed rather than the candidate code (validation_environment, provider_runtime, dependency_or_route, cancellation_or_timeout or base_drift); used with to=blocked, and to=pending is also accepted. base_drift means canonical main moved under a sound candidate (rebase needed): it is accepted only when git proves the card's recorded base oid is an ancestor of HEAD and a path the candidate changed differs between them, else refused with base_drift_unproven; it never counts toward the reject-depth cap.
        validation_amendment: Validation commands to amend the reworked card with, checked by the same rules as validation on aiworkhub_task_create, e.g. pytest -q tests/test_target.py; omit for no amendment.
        allowed_writes_amendment: Repo-relative paths to add to the card's allowed_writes (add-only); only with to=pending, otherwise refused with allowed_writes_amendment_requires_pending.
        read_first_amendment: Existing repo files, each optionally suffixed :N or :N-M, to add to the card's read_first (add-only, deduplicated); only with to=pending, otherwise refused with read_first_amendment_requires_pending; an absolute, .., .git, .aiworkhub/runtime or missing path is refused with read_first_amendment_invalid.
        validation_amendment_mode: How validation_amendment changes the card's validation: append (default, add new deduplicated commands), replace (the amendment becomes the whole list) or remove (drop each listed command, which must exactly equal an existing one, else validation_amendment_remove_unknown, plus its role); replace and remove only with to=pending (else validation_amendment_mode_requires_pending), and the result must keep the work_kind role gate (e.g. bugfix needs reproduction and regression) and not be empty; anything else is refused with validation_amendment_mode_invalid.
        validation_roles_amendment: Roles for a replace, one per validation_amendment command in the same order (each a quality_evidence validation role such as reproduction, regression or generic); required when the card carries validation_roles and refused with validation_amendment_roles_invalid outside replace or when misaligned.
        include_card: Card view to attach to the receipt: none (default), summary (baselines and evidence folded) or full (the exact post-transition card).
        lesson_candidate: Lesson text to commit for this decision in the same call, AFTER the reject landed; omit (the default) to commit the lesson separately and leave the reply exactly as before. With optional promote_ai_memory and extra_evidence_ids it runs aiworkhub_manager_learning_commit for the rejected request and returns its reply under learning_commit. A failed close-out never undoes the reject: ok stays true, the failure is reported under its own key, and learning_commit_owed stays in the reply. None of the lesson parameters reaches the core rejection call.
        promote_ai_memory: Set true together with lesson_candidate to also promote the lesson to AI memory; refused without a lesson, before anything changes. Default false.
        extra_evidence_ids: Additional evidence ids to cite with the lesson; only used together with lesson_candidate.
        no_new_lesson_reason: Instead of a lesson, record why none is owed (one of learning_commit_store.NO_NEW_LESSON_REASONS: duplicate_of_recorded_lesson, no_generalizable_cause, mechanical_change_only, evidence_insufficient or decision_not_about_code); the disposition is returned under learning_disposition. An unknown reason, or one passed together with lesson_candidate (learning_inline_conflict), is refused before anything changes.
        request_id: Optional identity assertion: the review request you are rejecting. It must equal the card's current review request, else the call is refused with request_id_mismatch (or request_id_unverifiable when the card names none) and nothing changes; omit to skip the check.
        relaunch: Set true to launch the rework worker for this card in the same call, after the reject has landed (the same launch aiworkhub_agent_launch_task would do with the card's own runner and topic); unset (the default) leaves the reply unchanged. Only with to=pending (else refused with relaunch_requires_pending) and not with failure_category base_drift or validation_environment, which start their own automatic validation replay (refused with relaunch_conflicts_with_automatic_replay). The launch reply is returned under relaunch; a failed or raising launch never undoes the reject: ok stays true and the failure is reported under relaunch. At the reject depth cap (NF-2026-02368) the refused launch is followed in the same call by the capped continuation aiworkhub_task_supersede(continue_capped=true) performs, with the stored reject reason as the successor's feedback, and the successor <task_id>-c<N> is launched with the same adapter: relaunch then carries continued_capped {predecessor_task_id, successor_task_id, delta_digest} plus the successor's launch reply (ok true only when it launched); a refused continuation reports ok false, the refusal under error and next_action naming that supersede call. Without relaunch, a to=pending reject that leaves the counted rejects at the cap (NF-2026-01111) adds continuation_next {reject_count, reject_cap, next_action} naming that same supersede call. A launch still running after 20 seconds is not waited for: relaunch is then {ok: null, state: dispatching, next_action: aiworkhub_agent_task_status(task_id=...)} and the launch finishes in the background (never launch again). Default false.
        relaunch_adapter_id: Adapter for the relaunch; empty (default) derives it from the card's runner. Only used with relaunch=true.
        validation_only: Set true to re-validate the same retained candidate after a canonical/base fix, without picking a failure_category: once the reject lands it starts the provider-free validation-only replay a base_drift or validation_environment reject starts, whatever the category, reported under automatic_validation_replay (with validation_only true on the receipt); only with to=pending (else refused with validation_only_requires_pending) and not with relaunch (refused with validation_only_conflicts_with_relaunch), both before anything changes. Default false.
        immutable_inputs_amendment: The NEW full immutable_inputs list for the card (NF-2026-02528; it REPLACES the old list, so a renamed input drops its old path and no longer strands a launched card), each an existing repo-relative file with no :N suffix, e.g. ["src/new_name.py"]; only with to=pending, otherwise refused with immutable_inputs_amendment_requires_pending; an absolute, .., .git, .aiworkhub/runtime or missing path is refused with immutable_inputs_amendment_invalid naming immutable_inputs_entry. Allowed with validation_only; validated before anything changes, recorded as an immutable_inputs_amendments history entry and reported as immutable_inputs_amendment_applied. Omit or pass an empty list for no change.
        host_commands_amendment: Host-lane commands (argv lists, run without a shell by the coordinator host validation stage, parsed by the same host-spec parser as task creation, so a build moves to the host lane without a new card) to append to the card's host_commands, deduplicated by exact argv, e.g. [["cmake", "--build", "build"]]; only with to=pending, otherwise refused with host_commands_amendment_requires_pending; a shell-operator token, more than 16 commands in the merged list or an argv over its limits is refused with host_commands_amendment_invalid and the parser reason. Allowed with validation_only; validated before anything changes, recorded as a host_commands_amendments history entry and reported as host_commands_amendment_applied; accept then refuses with host_validation_pending until the next request's host stage has passed. The argv is never echoed. Omit or pass an empty list for no change.
    """

    refusal = _include_card_refusal(include_card) or _learning_closeout_refusal(
        lesson_candidate=lesson_candidate,
        promote_ai_memory=promote_ai_memory,
        no_new_lesson_reason=no_new_lesson_reason,
    )
    if refusal is None and validation_only:
        # NF-2026-01107: refused before anything is committed, ahead of the
        # relaunch checks so the validation_only cause is the one named.
        if relaunch:
            refusal = {"ok": False, "error": "validation_only_conflicts_with_relaunch"}
        elif to != "pending":
            refusal = {"ok": False, "error": "validation_only_requires_pending"}
    if refusal is None and relaunch:
        # NF-2026-02167: refused before anything is committed.
        if to != "pending":
            refusal = {"ok": False, "error": "relaunch_requires_pending"}
        elif failure_category in accept_failure_cause.INFRA_REJECT_REPLAY_CATEGORIES:
            # That reject starts its own automatic validation replay; a second
            # launch would double it.
            refusal = {"ok": False, "error": "relaunch_conflicts_with_automatic_replay"}
    if refusal is None and request_id is not None:
        refusal = _current_request_assertion_refusal(
            task_id, request_id, schema_id="aiworkhub.reject_review_receipt.v1"
        )
    if refusal is not None:
        return refusal
    kwargs: dict[str, Any] = {"task_id": task_id, "reason": reason, "to": to}
    # Preserve the established public call shape for callers that do not use
    # the optional typed residual contract.  This also keeps older embedded
    # runtimes/mocks compatible while newer callers can opt into the field.
    if residual_identities is not None:
        kwargs["residual_identities"] = residual_identities
    if predecessor_request_id is not None:
        kwargs["predecessor_request_id"] = predecessor_request_id
    if failure_category is not None:
        kwargs["failure_category"] = failure_category
    if validation_amendment is not None:
        kwargs["validation_amendment"] = validation_amendment
    if allowed_writes_amendment:
        kwargs["allowed_writes_amendment"] = allowed_writes_amendment
    if read_first_amendment:
        kwargs["read_first_amendment"] = read_first_amendment
    if validation_amendment_mode != "append":
        kwargs["validation_amendment_mode"] = validation_amendment_mode
    if validation_roles_amendment is not None:
        kwargs["validation_roles_amendment"] = validation_roles_amendment
    if validation_only:
        kwargs["validation_only"] = True
    if immutable_inputs_amendment:
        kwargs["immutable_inputs_amendment"] = immutable_inputs_amendment
    if host_commands_amendment:
        kwargs["host_commands_amendment"] = host_commands_amendment
    result = core.reject_review(**kwargs)
    card = _envelope_card(result)
    extra = (
        _reject_review_receipt_fields(card, task_id=task_id, reason=reason, to=to)
        if card is not None and isinstance(result, dict) and result.get("ok")
        else None
    )
    receipt = _lifecycle_receipt(
        result,
        schema_id="aiworkhub.reject_review_receipt.v1",
        task_id=task_id,
        include_card=include_card,
        extra=extra,
    )
    # NF-2026-01764: the learning close-out runs BEFORE reviewer-process
    # cleanup, and that cleanup defers any OSError (WinError 5) to the storage
    # janitor, so a held handle can neither skip the lesson nor fail the
    # committed reject.
    # NF-2026-01972: an archive/supersede reject writes no rework fields, so the
    # reviewed launch id resolved for the receipt is passed through explicitly.
    receipt = _with_learning_closeout(
        receipt,
        task_id=task_id,
        request_id=(extra or {}).get("request_id"),
        lesson_candidate=lesson_candidate,
        promote_ai_memory=promote_ai_memory,
        extra_evidence_ids=extra_evidence_ids,
        no_new_lesson_reason=no_new_lesson_reason,
        skip_unresolved=True,
    )
    if isinstance(result, dict) and result.get("ok") is True and isinstance(receipt, dict):
        _attach_reviewer_process_cancellation(
            receipt, rejected_request_id=str((extra or {}).get("request_id") or "")
        )
        # NF-2026-02189: last, so a replay that cannot start skips nothing above.
        replay_category = receipt.get("failure_category")
        infra_replay = (
            to in ("blocked", "pending")
            and isinstance(replay_category, str)
            and replay_category in accept_failure_cause.INFRA_REJECT_REPLAY_CATEGORIES
        )
        if validation_only:
            # NF-2026-01107: the manager asked for a re-validation of the same
            # candidate; at most one replay, whatever the category.
            receipt["validation_only"] = True
        if infra_replay or validation_only:
            receipt["automatic_validation_replay"] = _automatic_validation_replay(
                task_id,
                str(replay_category) if infra_replay else _VALIDATION_ONLY_REJECT_LABEL,
                card or {},
                feedback_reason=(
                    None
                    if infra_replay
                    else "Validation-only replay requested by the manager's reject"
                ),
            )
            _refresh_receipt_status(receipt, task_id=task_id, include_card=include_card)
            # NF-2026-02848: the receipt names the real resulting replay state.
            replay_report = receipt["automatic_validation_replay"]
            if isinstance(replay_report, dict):
                if replay_report.get("state") == "replay_owed":
                    receipt["replay_state"] = "replay_owed"
                    receipt["replay_owed"] = replay_report.get("replay_owed")
                elif replay_report.get("succeeded") is True:
                    receipt["replay_state"] = "started"
        # NF-2026-02167: after the reject is committed; a failed launch never
        # undoes it, the failure is reported under ``relaunch``.
        # NF-2026-02573: only recorded here; ``_serialize_reject_then_relaunch``
        # launches once the lifecycle lock is released, with a bounded reply.
        # NF-2026-02835: one decision; a reject that does not relaunch says so on the card.
        decision = validation_auto_rework.relaunch_decision(requested=relaunch)
        if decision["relaunch"]:
            receipt[_PENDING_RELAUNCH_KEY] = (task_id, relaunch_adapter_id)
        else:
            validation_auto_rework.record_decline(
                None, task_id, str((extra or {}).get("request_id") or ""), decision["reason"]
            )
            if to == "pending" and card is not None:
                # NF-2026-01111: without relaunch a reject that reached the cap
                # names the continuation instead of leaving it to the next launch.
                continuation_next = _continuation_next_after_reject(task_id, card)
                if continuation_next is not None:
                    receipt["continuation_next"] = continuation_next
    return receipt


def _continuation_next_after_reject(
    task_id: str, card: Mapping[str, Any]
) -> dict[str, Any] | None:
    """NF-2026-01111: ``{reject_count, reject_cap, next_action}`` once the cap is reached.

    The count is the review packet's (``completion_inbox.reject_depth_fields``,
    the one ``aiworkhub_task_show`` reports) read from the post-reject card; an
    unknown count or one below the cap yields ``None``. Never raises: the
    committed reject must be reported.
    """

    try:
        depth = completion_inbox.reject_depth_fields(dict(card))
    except Exception:  # noqa: BLE001 -- the committed reject must still be reported
        return None
    count = depth.get("reject_count")
    cap = depth.get("reject_cap")
    if count is None or cap is None or count < cap:
        return None
    return {
        "reject_count": count,
        "reject_cap": cap,
        "next_action": completion_inbox.continue_capped_next_action(task_id),
    }


def _launch_task_once(
    *, task_id: str, request_id: str | None = None, **launch_kwargs: Any
) -> Any:
    """``_launch_task_internal``, at most one at a time per card (NF-2026-02861).

    Launches of different cards run in parallel.  A second launch of a card
    still being launched is answered with the first one's request id and
    touches neither the card nor the ledger.  The claim covers the whole call,
    its validation-replay retry included, and is released however it ends.
    """

    reserved = {"request_id": request_id} if request_id is not None else {}
    with process_launcher_ext8.task_launch_claim(task_id, request_id) as holder:
        if holder is None:
            return _launch_task_internal(task_id=task_id, **launch_kwargs, **reserved)
    return _with_runtime_generation(
        process_launcher_ext8.launch_in_progress_reply(task_id, holder)
    )


def _relaunch_launch_reply(
    task_id: str, adapter_id: str | None, *, request_id: str | None = None
) -> dict[str, Any]:
    """One ``_launch_task_internal`` call as a ``relaunch`` reply; never raises."""

    # NF-2026-02711: the reserved id is passed only when one was reserved.
    reserved = {"request_id": request_id} if request_id is not None else {}
    try:
        # NF-2026-02573/02861: admitted like every other launch, as
        # aiworkhub_agent_launch_task is, never under the lifecycle lock.
        launched = _launch_task_once(task_id=task_id, adapter_id=adapter_id, **reserved)
    except Exception as exc:  # noqa: BLE001 - the committed reject must still be reported
        return {"ok": False, "error": f"relaunch_raised:{type(exc).__name__}"}
    if not isinstance(launched, dict):
        return {"ok": False, "error": "relaunch_reply_invalid"}
    return {**launched, "ok": launched.get("ok") is True}


def _reject_depth_cap_refusal(launched: Mapping[str, Any]) -> str:
    """The launcher's reject-depth-cap refusal in a refused launch reply, else ``""``."""

    from . import launch_replay_guard

    if launched.get("ok") is True:
        return ""
    for key in ("blocked_reason", "error", "stderr"):
        value = launched.get(key)
        if isinstance(value, str) and value.startswith(
            launch_replay_guard.REJECT_DEPTH_CAP_REACHED_REASON
        ):
            return value
    return ""


def _continue_capped_after_reject(task_id: str, *, adapter_id: str | None) -> dict[str, Any]:
    """NF-2026-02368: continue a reject-depth-capped card and launch its successor.

    The same continuation ``aiworkhub_task_supersede(continue_capped=true)`` runs,
    with an empty reason: the successor's feedback is the reject reason the
    card already stores, so nothing is retyped.  A refused continuation names
    the exact follow-up call; nothing here raises or undoes the reject.
    """

    from . import capped_continuation, server_ext

    next_action = completion_inbox.continue_capped_next_action(task_id)
    try:
        # NF-2026-02573: the relaunch runs off the reject's lifecycle lock, so the
        # continuation -- a lifecycle write -- takes it itself (never nested in
        # the launch lock: the NF-2026-02570 order is lifecycle -> launch only).
        with _TASK_LIFECYCLE_WRITE_LOCK:
            outcome = core.continue_capped_task(task_id=task_id, reason="", by="")
    except capped_continuation.AlreadyContinued as exc:
        # NF-2026-02871: continued already (a retried or racing call): launch that successor.
        return server_ext.relaunch_already_continued(
            task_id, exc, adapter_id=adapter_id, launch_reply=_relaunch_launch_reply
        )
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "next_action": next_action}
    except Exception as exc:  # noqa: BLE001 - the committed reject must still be reported
        error = f"continuation_raised:{type(exc).__name__}"
        # NF-2026-02871: a step after the supersede committed raised; launch it anyway.
        return server_ext.relaunch_if_continued(
            task_id, error, adapter_id=adapter_id, launch_reply=_relaunch_launch_reply
        ) or {"ok": False, "error": error, "next_action": next_action}
    continuation = outcome.get("continuation") if isinstance(outcome, dict) else None
    if (
        not isinstance(outcome, dict)
        or outcome.get("ok") is not True
        or not isinstance(continuation, Mapping)
        or not str(continuation.get("successor_task_id") or "").strip()
    ):
        from .launch_request_reservation import refusal_reason

        # NF-2026-02711: never ``stderr``; one bounded line of the reason only.
        error = refusal_reason(outcome, "") if isinstance(outcome, dict) else ""
        return server_ext.relaunch_if_continued(
            task_id, error or "continuation_failed", adapter_id=adapter_id,
            launch_reply=_relaunch_launch_reply,
        ) or {
            "ok": False,
            "error": error or "continuation_failed",
            "next_action": next_action,
        }
    successor = str(continuation["successor_task_id"]).strip()
    continued = {
        "predecessor_task_id": task_id,
        "successor_task_id": successor,
        "delta_digest": str(continuation.get("delta_digest") or ""),
    }
    # A failed successor launch still reports the continuation that landed.
    return {**_relaunch_launch_reply(successor, adapter_id), "continued_capped": continued}


def _relaunch_after_reject(
    task_id: str, *, adapter_id: str, request_id: str | None = None
) -> dict[str, Any]:
    """Launch the rejected card's retry; never raises, never undoes the reject.

    At the reject depth cap the launch is refused; the card is then continued
    as a capped successor and that successor is launched (NF-2026-02368) with
    an id of its own -- ``request_id`` (NF-2026-02711) is the retry's only.
    """

    adapter = str(adapter_id or "").strip() or None
    launched = _relaunch_launch_reply(task_id, adapter, request_id=request_id)
    return _relaunch_continue(task_id, adapter, request_id, launched)


def _relaunch_continue(
    task_id: str, adapter: str | None, request_id: str | None, launched: dict[str, Any]
) -> dict[str, Any]:
    """The rest of ``_relaunch_after_reject`` once its retry replied.

    NF-2026-02916: a detached retry launch hands its reply back here, because
    the capped continuation is written on this server's verified manager route.
    """

    if not _reject_depth_cap_refusal(launched):
        return launched
    reply = _continue_capped_after_reject(task_id, adapter_id=adapter)
    successor_id = str(reply.get("request_id") or "") if isinstance(reply, dict) else ""
    if request_id and successor_id and successor_id != request_id:
        # NF-2026-02711: the reserved retry id names the successor's launch, so
        # a caller holding it from a ``dispatching`` reply finds the live one.
        # ``record_successor`` never raises; only the manager lookup is guarded.
        from . import launch_request_reservation

        try:
            manager = process_launcher.default_manager()
        except Exception:  # noqa: BLE001 - the reply still reaches the caller
            manager = None
        if manager is not None:
            launch_request_reservation.record_successor(manager, request_id, successor_id)
    return reply


def _launch_dispatching_reply(task_id: str, request_id: str) -> dict[str, Any]:
    """NF-2026-02573/02711: the reply for a launch still running past the bound."""

    from .launch_request_reservation import DISPATCH_RESERVATION_STATE

    return {
        "ok": None,
        "state": DISPATCH_RESERVATION_STATE,
        "request_id": request_id,
        "task_id": task_id,
        "next_action": f"aiworkhub_agent_task_status(request_id={request_id})",
    }


def _bounded_launch(
    task_id: str,
    launch: Any,
    *,
    runner: str | None = None,
    topic: str | None = None,
    adapter_id: str | None = None,
    spec: dict[str, Any] | None = None,
    finish: Any = None,
) -> Any:
    """NF-2026-02711: reserve a launch's request id, then reply within a bound.

    The id is reserved durably (a ``dispatching`` launch-log row) before any
    slow work, and ``launch(request_id)`` runs once, in a daemon thread that
    runs beside other cards' launches, never cancelled.  A launch ending
    within ``_RELAUNCH_REPLY_BOUND_SECONDS`` is replied exactly as before (its
    exception re-raised); past it the reply is ``dispatching`` WITH the
    reserved id, which ``aiworkhub_agent_task_status`` resolves at once.  A
    reservation that cannot be written refuses the launch (never launched
    without an id the caller can poll).  Whatever the launch did, the reserved
    id never stays ``dispatching`` once it returned or raised.

    NF-2026-02916: ``spec`` names the same launch serializably (``launch_job``
    kinds).  With the detached owner registered (``main``), the launch runs in a
    detached process that adopts the reservation and outlives this server, so a
    client killing the server mid-launch no longer kills its provisioning; the
    reply is its result within the bound, or ``dispatching`` past it.
    """

    from . import launch_job, launch_request_reservation

    try:
        manager = process_launcher.default_manager()
        reserve = getattr(manager, "reserve_launch_request", None)
        request_id = (
            reserve(
                task_id=task_id, runner=runner, topic=topic, adapter_id=adapter_id
            )
            if callable(reserve)
            else None
        )
    except Exception as exc:  # noqa: BLE001 - fail closed, named, even after a reject
        return {
            "ok": False,
            "task_id": task_id,
            "state": "refused",
            "error": f"launch_reservation_failed:{type(exc).__name__}",
        }
    if not callable(reserve):
        # Capability probe: a manager without durable reservation (a test
        # double or a pre-NF-2026-02711 manager) mints its own id inside
        # launch, so it runs synchronously with the unchanged reply shape and
        # no reservation exists that could be stranded in ``dispatching``.
        return launch(None)
    # ``finish(request_id, reply)``: what the detached launch's reply still needs
    # on this server (the relaunch's capped continuation).
    mode, detail = launch_job.run_detached(
        manager, request_id, task_id, spec, bound_seconds=_RELAUNCH_REPLY_BOUND_SECONDS,
        finish=finish,
    )
    if mode == launch_job.MODE_REPLY:
        return detail
    if mode == launch_job.MODE_DISPATCHING:
        return {**_launch_dispatching_reply(task_id, request_id), **detail}
    outcome: dict[str, Any] = {}
    context = contextvars.copy_context()

    def run() -> None:
        # NF-2026-02861: in flight here from the reservation until it is settled,
        # so a live launch still waiting past its lease keeps its ``dispatching`` id.
        with process_launcher_ext8.reservation_in_flight(str(request_id or "")):
            try:
                outcome["reply"] = context.run(launch, request_id)
            except BaseException as exc:  # noqa: BLE001 - re-raised on the request thread
                outcome["raised"] = exc
            finally:
                raised = outcome.get("raised")
                launch_request_reservation.settle_unrecorded(
                    manager, request_id, outcome.get("reply"),
                    f"dispatch_raised:{type(raised).__name__}" if raised is not None else "",
                )

    worker = threading.Thread(
        target=run, name=f"aiworkhub-launch-{request_id}", daemon=True
    )
    worker.start()
    worker.join(_RELAUNCH_REPLY_BOUND_SECONDS)
    if worker.is_alive():
        return {**_launch_dispatching_reply(task_id, request_id), **detail}
    if "raised" in outcome:
        raise outcome["raised"]
    return outcome.get("reply")


def _bounded_relaunch_after_reject(task_id: str, *, adapter_id: str) -> dict[str, Any]:
    """NF-2026-02573: ``_relaunch_after_reject`` with the reply bounded in time.

    Runs through ``_bounded_launch`` (NF-2026-02711), so a relaunch past the
    bound replies ``dispatching`` with the retry's reserved request id.  Called
    only after the lifecycle lock is released; the launch lock is taken inside
    the launch, for its admission decision only (NF-2026-02861), never around
    the capped continuation, which re-takes the lifecycle lock (lifecycle ->
    launch only).
    """

    def relaunch(request_id: str) -> dict[str, Any]:
        try:
            return _relaunch_after_reject(
                task_id, adapter_id=adapter_id, request_id=request_id
            )
        except Exception as exc:  # noqa: BLE001 - the committed reject must still be reported
            return {"ok": False, "error": f"relaunch_raised:{type(exc).__name__}"}

    adapter = str(adapter_id or "").strip() or None

    def continue_relaunch(request_id: str, launched: dict[str, Any]) -> dict[str, Any]:
        # NF-2026-02916: a detached retry's reply, continued on this server.
        try:
            return _relaunch_continue(task_id, adapter, request_id, launched)
        except Exception as exc:  # noqa: BLE001 - the committed reject must still be reported
            return {"ok": False, "error": f"relaunch_raised:{type(exc).__name__}"}

    from . import server_ext

    reply = _bounded_launch(
        task_id, relaunch, adapter_id=adapter,
        spec={"kind": "relaunch_after_reject", "kwargs": {"adapter_id": adapter}},
        # NF-2026-02871: a late finish launches the successor in this request's context.
        finish=server_ext.in_request_context(continue_relaunch),
    )
    if not isinstance(reply, dict):
        # The thread ended without a reply: unknown is never reported as launched.
        return {"ok": False, "error": "relaunch_reply_missing"}
    return reply


def _refresh_receipt_status(
    receipt: dict[str, Any], *, task_id: str, include_card: str
) -> None:
    """Report the card as it stands after the automatic replay (NF-2026-02254).

    The reject receipt was projected before the replay recovered and launched
    the card, so it said ``blocked`` while ``aiworkhub_task_show`` and
    ``aiworkhub_agent_task_status`` already saw the replay's state.  Re-read
    through the same ``show_task`` path task_show uses; the status the reject
    itself left stays under ``status_at_reject`` when it differs.  A failed
    read keeps the projected status and names the failure under
    ``status_refresh``; it never fails the committed reject.
    """
    try:
        live, error = core._live_card(task_id)
    except Exception as exc:  # noqa: BLE001 -- the committed reject must still reply
        live, error = None, {"stderr": f"live_card_raised:{type(exc).__name__}"}
    if live is None:
        detail = str((error or {}).get("stderr") or "live_card_unavailable")
        receipt["status_refresh"] = {
            "ok": False,
            "reason": detail[:_AUTOMATIC_REPLAY_REASON_MAX_CHARS],
        }
        return
    status_at_reject = receipt.get("status")
    receipt["status"] = live.get("status")
    receipt["worker_status"] = live.get("worker_status")
    receipt.update(_card_identity(live))
    view = _card_view(live, include_card)
    if view is not None:
        receipt["card"] = view
    if status_at_reject != receipt["status"]:
        receipt["status_at_reject"] = status_at_reject


_AUTOMATIC_REPLAY_REASON_MAX_CHARS = 500
# NF-2026-01107: the replay label of an explicit ``validation_only`` reject; it
# names no failure category, because the manager asserted none.
_VALIDATION_ONLY_REJECT_LABEL = "manager_validation_only"


def _attach_reviewer_process_cancellation(
    receipt: dict[str, Any], *, rejected_request_id: str
) -> None:
    """Cancel a COMMITTED reject's reviewer processes without failing the reply.

    NF-2026-01764: measured on 2026-10-27, ``[WinError 5] Access is denied``
    escaped this post-commit step as the tool's error while a handle still
    held the reviewer's files, so the manager could not see that the reject
    had landed.  Any ``OSError`` -- per request inside
    ``cancel_disposed_reviewer_processes`` or from the call as a whole -- is
    reported under ``cleanup_deferred`` with a ``stage``; only
    ``workspace_cleanup`` is left for the storage GC / stranded-worktree
    recovery.  It is never retried here and ``ok`` stays.
    """
    try:
        manager = process_launcher.default_manager()
        cancellation = manager.cancel_disposed_reviewer_processes(
            receipt.get("reviewer_finalization") or [],
            rejected_request_id=rejected_request_id,
        )
    except OSError as exc:
        cancellation = process_launcher.deferred_reviewer_process_cancellation(
            exc, f"rejected_request:{rejected_request_id}"
        )
    receipt["reviewer_process_cancellation"] = cancellation
    deferred = cancellation.get("cleanup_deferred") if isinstance(cancellation, dict) else None
    if deferred:
        receipt["cleanup_deferred"] = list(deferred)


# NF-2026-02870: the automatic replay is provider-free or it is refused.
# ``launch`` has two inline provider routes (no grant on the card; the
# NF-02623 base-conflict fall-through that drops the grant and reruns the task
# on a provider).  Either one ran a full provider worker inside a "replay",
# then reported ``launch_refused:`` with no cause and could not undo.
_PROVIDER_FREE_REPLAY_ONLY: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "aiworkhub_provider_free_replay_only", default=False
)
_PROVIDER_FREE_GUARD_LOCK = threading.Lock()
_BASE_CONFLICT_PROVIDER_FREE_REFUSAL = "replay_base_conflict_provider_free_only"
_REPLAY_LAUNCH_NO_CAUSE = "launch_returned_no_cause"
_REPLAY_LAUNCH_CAUSE_MAX_CHARS = 300


def _install_provider_free_base_conflict_guard() -> None:
    """Make the base-conflict grant drop refuse while a replay launch runs.

    ``launch_isolated`` resolves ``drop_replay_grant_for_base_conflict`` when it
    needs it; a refusal there is returned as a blocked launch with the grant
    intact, so no provider starts and the reject can be undone.  Only a launch
    made through ``_provider_free_replay_launch`` is affected; the wrapper is
    installed once.
    """
    from . import promotion_merge

    with _PROVIDER_FREE_GUARD_LOCK:
        original = promotion_merge.drop_replay_grant_for_base_conflict
        if getattr(original, "_provider_free_guard", False):
            return

        @wraps(original)
        def guarded(
            repo: Path, task_id: str, paths: Sequence[str], *, actor: str
        ) -> tuple[bool, str]:
            if _PROVIDER_FREE_REPLAY_ONLY.get():
                shown = ",".join(sorted(str(path) for path in paths))
                return False, f"{_BASE_CONFLICT_PROVIDER_FREE_REFUSAL}:{shown}"
            return original(repo, task_id, paths, actor=actor)

        guarded._provider_free_guard = True  # type: ignore[attr-defined]
        promotion_merge.drop_replay_grant_for_base_conflict = guarded


def _provider_free_replay_launch(task_id: str) -> dict[str, Any]:
    """Launch the replay with the provider fall-through disabled."""
    _install_provider_free_base_conflict_guard()
    token = _PROVIDER_FREE_REPLAY_ONLY.set(True)
    try:
        return process_launcher.default_manager().launch(task_id=task_id)
    finally:
        _PROVIDER_FREE_REPLAY_ONLY.reset(token)


def _replay_grant_refusal(task_id: str) -> str | None:
    """Name why the live card does not hold a provider-free replay grant, or None.

    Without the grant ``launch`` would run an ordinary provider worker.  The
    predicate is the launcher's own, imported rather than restated.  A card
    that cannot be read is not judged here: ``launch`` reads the same card in
    its own preflight and refuses before claiming or starting anything.
    """
    card, error = core._live_card(task_id)
    if error or card is None:
        return None
    try:
        grant = process_launcher.validation_only_replay_authorization(card, task_id)
    except ValueError as exc:
        return f"replay_grant_invalid:{exc}"[:_REPLAY_LAUNCH_CAUSE_MAX_CHARS]
    return None if grant is not None else "replay_grant_absent"


def _replay_launch_refusal_cause(launched: Mapping[str, Any]) -> str:
    """Name why a launch receipt is not a started provider-free replay.

    Never empty: a successful provider receipt carries no ``blocked_reason`` or
    ``stderr``, which used to render as ``launch_refused:`` with no cause.
    """
    request_id = str(launched.get("request_id") or "")
    conflict = launched.get("replay_base_conflict_paths")
    if conflict or launched.get("replay_fallback"):
        shown = ",".join(str(path) for path in conflict) if isinstance(conflict, list) else ""
        cause = f"provider_fallback_launched:{request_id or 'no_request_id'}:{shown}"
    elif launched.get("ok") is True and launched.get("provider_launched") is not False:
        cause = f"provider_launched:{request_id or 'no_request_id'}"
    elif launched.get("ok") is True and not request_id:
        cause = "request_id_missing"
    else:
        cause = str(
            launched.get("blocked_reason")
            or launched.get("stderr")
            or (f"state:{launched['state']}" if launched.get("state") else "")
            or f"{_REPLAY_LAUNCH_NO_CAUSE}:ok={launched.get('ok')}"
        )
    return cause[:_REPLAY_LAUNCH_CAUSE_MAX_CHARS]


def _undo_infra_reject_replay(task_id: str, *, preimage: Mapping[str, Any]) -> dict[str, Any]:
    """Put a card back as its infrastructure reject left it (NF-2026-02189)."""
    card, error = core._live_card(task_id)
    if error:
        return error
    assert card is not None
    actor = core._verified_manager_actor()
    command = ["undo-infra-reject-replay", task_id, "--runner", actor]
    blocked = core._canonical_write_gate(
        "recover-blocked-rework",
        runner=core.CODEX_RUNNER,
        topic=str(card.get("topic") or ""),
        coordinator_capability=True,
        task_id=task_id,
    )
    if blocked is not None:
        return blocked
    try:
        ok, state = task_store.undo_infra_reject_replay(
            core.repo_root(), task_id, preimage=preimage, actor=actor
        )
    except task_store.TaskStoreError as exc:
        return core._canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    return core._canonical_result(
        ok=ok,
        returncode=0 if ok else 1,
        stdout=state if ok else "",
        stderr="" if ok else f"undo_infra_reject_replay_failed:{state}",
        command=command,
    )


# NF-2026-02590: the candidate refusals that mean the retained predecessor's
# bytes are gone (retention collected them), as opposed to tampered.  Every
# other refusal -- hash_mismatch, symlink_parent, not_regular_file, manifest,
# identity, evidence, the one-shot cap -- keeps the fail-closed reply.
_REPLAY_WORKSPACE_GONE_CANDIDATE_REFUSALS = frozenset(
    {"read_failed", "absent_expected_present", "unreadable"}
)
_REPLAY_RECOVERY_FAILED_PREFIX = "recover_blocked_rework_failed:"
_MISSING_WORKSPACE_REFUSAL_MAX_CHARS = 300


def _replay_recovery_refusal(recovery: Mapping[str, Any]) -> str:
    """The refusal text of one refused ``core.recover_blocked_rework`` reply."""
    return str(recovery.get("reason") or recovery.get("stderr") or "")


def _replay_workspace_gone(task_id: str, refused: str) -> bool:
    """Whether a validation-only recovery refused only because the pinned
    predecessor's worktree is gone (NF-2026-02590).

    ``validation_only_replay_workspace_invalid`` counts only when the live
    card's recorded predecessor workspace path is no longer a directory; an
    unreadable card or an unrecorded path fails closed (False).
    ``validation_only_replay_candidate_bytes_unverified`` (NF-2026-02843) never
    counts: task_store returns it only when a quarantined copy exists but does
    not hold the sealed bytes, which is tampering, not a collected worktree;
    a collected worktree with no copy still answers workspace_invalid
    (NF-2026-02879).
    """
    code = refused.strip().removeprefix(_REPLAY_RECOVERY_FAILED_PREFIX)
    head, _sep, rest = code.partition(":")
    if head == "validation_only_replay_candidate_invalid":
        return rest.partition(":")[0] in _REPLAY_WORKSPACE_GONE_CANDIDATE_REFUSALS
    if code == task_store.REPLAY_CANDIDATE_BYTES_UNVERIFIED_REASON:
        return False
    if code != "validation_only_replay_workspace_invalid":
        return False
    try:
        live = task_store.get_task(core.repo_root(), task_id)
    except Exception:  # noqa: BLE001 -- unknown is never "gone"
        return False
    predecessor = live.get("rework_predecessor") if isinstance(live, dict) else None
    workspace = predecessor.get("workspace") if isinstance(predecessor, dict) else None
    recorded = str(workspace.get("path") or "").strip() if isinstance(workspace, dict) else ""
    if not recorded:
        return False
    path = Path(recorded)
    return path.is_absolute() and not path.is_symlink() and not path.is_dir()


def _ordinary_relaunch_after_missing_workspace(
    task_id: str, refusal: str, feedback: str
) -> tuple[str, bool, str | None]:
    """Relaunch normally once a replay's predecessor workspace is gone.

    NF-2026-02590.  A blocked card is first recovered without replay; a
    pending card is launched as it is.  Returns ``(reason, succeeded,
    request_id)``.  Any refusal leaves the card where it is -- never failed
    or archived -- and is reported as ``ordinary_relaunch_refused:<reason>``.
    """
    shown = refusal.strip().removeprefix(_REPLAY_RECOVERY_FAILED_PREFIX)[
        :_MISSING_WORKSPACE_REFUSAL_MAX_CHARS
    ]
    try:
        live = task_store.get_task(core.repo_root(), task_id)
    except Exception as exc:  # noqa: BLE001 -- the committed reject must still reply
        return f"ordinary_relaunch_refused:card_read_raised:{type(exc).__name__}", False, None
    status = str((live or {}).get("status") or "").strip().lower()
    if status == "blocked":
        try:
            recovered = core.recover_blocked_rework(
                task_id,
                feedback_reason=(
                    f"{feedback}; validation_only_replay_workspace_missing:{shown}"
                ),
            )
        except Exception as exc:  # noqa: BLE001 -- the committed reject must still reply
            return f"ordinary_relaunch_refused:recovery_raised:{type(exc).__name__}", False, None
        if recovered.get("ok") is not True:
            refused = _replay_recovery_refusal(recovered)[:_MISSING_WORKSPACE_REFUSAL_MAX_CHARS]
            return f"ordinary_relaunch_refused:{refused}", False, None
    elif status != "pending":
        return f"ordinary_relaunch_refused:not_relaunchable:current={status}", False, None
    try:
        core.scrub_coordinator_capability_from_environment()
        launched = process_launcher.default_manager().launch(task_id=task_id)
    except Exception as exc:  # noqa: BLE001 -- the committed reject must still reply
        return f"ordinary_relaunch_refused:launch_raised:{type(exc).__name__}", False, None
    request_id = str(launched.get("request_id") or "") or None
    if launched.get("ok") is True and request_id:
        return f"ordinary_relaunch_after_missing_workspace:{shown}", True, request_id
    blocked_reason = str(launched.get("blocked_reason") or launched.get("stderr") or "")
    shown_block = blocked_reason[:_MISSING_WORKSPACE_REFUSAL_MAX_CHARS]
    return f"ordinary_relaunch_refused:launch_refused:{shown_block}", False, request_id


def _automatic_validation_replay(
    task_id: str,
    category: str,
    card: Mapping[str, Any],
    *,
    feedback_reason: str | None = None,
) -> dict[str, Any]:
    """Start the one provider-free replay an infrastructure reject earns.

    NF-2026-02189.  Runs after the reject committed, so nothing here can undo
    it: every failure is reported in the returned record and ``ok`` stays true.
    A replay that cannot start puts the card back as the reject left it.  The
    launch omits runner, topic and adapter, so ``ProcessManager.launch`` derives
    them exactly as ``aiworkhub_agent_launch_task`` does.

    NF-2026-01107: an explicit ``validation_only`` reject reuses this path with
    ``category`` = ``_VALIDATION_ONLY_REJECT_LABEL`` and its own
    ``feedback_reason``; omitted, the infrastructure feedback text is used.
    """

    def report(
        reason: str,
        *,
        attempted: bool = True,
        succeeded: bool = False,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        return {
            "attempted": attempted,
            "succeeded": succeeded,
            "reason": vscode_lm_activity.redact_text(reason, parse_json=False)[
                :_AUTOMATIC_REPLAY_REASON_MAX_CHARS
            ],
            "request_id": request_id,
        }

    rejection = card.get("rejection_disposition")
    if isinstance(rejection, dict) and rejection.get("rejected_validation_only_replay") is True:
        # NF-2026-01139 / NF-2026-02929: the policy owns this decision, shared
        # with the recovery transaction.  base_drift replays again onto a new
        # proven HEAD; validation_environment replays again under the
        # recovery's per-(candidate, failure signature) cap; every other
        # category keeps the one-shot refusal.
        refusal = validation_replay_policy.base_drift_replay_refusal(rejection)
        if refusal is not None:
            return report(refusal, attempted=False)
    replay_feedback = (
        feedback_reason
        or f"Automatic validation-only replay after infrastructure reject: {category}"
    )

    class TimeoutAfterCommit(Exception):
        """A ``WriteLeaseTimeout`` raised once the recovery had taken its lease."""

    def validation_only_recovery(preimage_out: dict[str, Any]) -> dict[str, Any]:
        # NF-2026-02848: only a WriteLeaseTimeout is retried, within the bound
        # core owns, and only while ``preimage_out`` is empty: a filled preimage
        # means the recovery may have committed, so it is never run again.
        def attempt() -> dict[str, Any]:
            try:
                return core.recover_blocked_rework(
                    task_id,
                    feedback_reason=replay_feedback,
                    validation_only_replay=True,
                    infra_reject_preimage_out=preimage_out,
                )
            except core.db_writer.WriteLeaseTimeout as exc:
                if preimage_out:
                    raise TimeoutAfterCommit from exc
                raise

        return core.retry_on_write_lease_timeout(attempt)

    def recovery_raised(exc: Exception) -> dict[str, Any]:
        if isinstance(exc, TimeoutAfterCommit):
            committed = report("recovery_raised:WriteLeaseTimeout:after_commit")
            committed["state"] = "replay_not_started"
            committed["replay_owed"] = None
            return committed
        if not isinstance(exc, core.db_writer.WriteLeaseTimeout):
            return report(f"recovery_raised:{type(exc).__name__}")
        # The replay could not start under load: pin it on the card so it is
        # restartable without a provider, and say so instead of "failed".
        recorded = core.record_replay_owed(
            task_id, category=category, feedback_reason=replay_feedback
        )
        owed = recorded.get("ok") is True
        reason = f"replay_owed:recovery_raised:{type(exc).__name__}" if owed else (
            f"recovery_raised:{type(exc).__name__};{recorded.get('error')}"
        )
        owed_report = report(reason)
        owed_report["state"] = "replay_owed" if owed else "replay_not_started"
        owed_report["replay_owed"] = recorded.get(core.REPLAY_OWED_KEY) if owed else None
        return owed_report

    preimage: dict[str, Any] = {}
    try:
        recovery = validation_only_recovery(preimage)
    except Exception as exc:  # noqa: BLE001 -- the committed reject must still reply
        return recovery_raised(exc)
    if recovery.get("ok") is not True:
        first_refusal = _replay_recovery_refusal(recovery)
        if _replay_workspace_gone(task_id, first_refusal):
            # NF-2026-02590: retention collected the predecessor mid-replay.
            # One retry with a fresh preimage picks up the NF-01655 sealed
            # rebuild once the janitor has finished; a workspace still gone
            # falls back to an ordinary relaunch.
            preimage = {}
            try:
                recovery = validation_only_recovery(preimage)
            except Exception as exc:  # noqa: BLE001 -- the committed reject must still reply
                return recovery_raised(exc)
            if recovery.get("ok") is not True and _replay_workspace_gone(
                task_id, _replay_recovery_refusal(recovery)
            ):
                reason, succeeded, relaunch_request_id = (
                    _ordinary_relaunch_after_missing_workspace(
                        task_id, first_refusal, replay_feedback
                    )
                )
                return report(reason, succeeded=succeeded, request_id=relaunch_request_id)
    if recovery.get("ok") is not True:
        refused = _replay_recovery_refusal(recovery)
        if validation_replay_policy.REPEATED_REFUSAL in refused:
            # NF-2026-02253: this candidate already had its one replay for
            # this exact environment failure; nothing was started.
            return report(
                f"{validation_replay_policy.SKIP_REASON}:{category}", attempted=False
            )
        refused_report = report(f"recovery_refused:{refused}")
        if task_store.REPLAY_CANDIDATE_READ_FAILED_REFUSAL in refused:
            # NF-2026-02515: the retained candidate could not be read (its OS
            # error is named in ``reason``), so a validation-only replay cannot
            # prove it; the manager's next step is a relaunch.
            refused_report["next_action"] = "relaunch_required"
            refused_report["advisory"] = {
                "kind": "replay_candidate_read_failed",
                "next_action": "relaunch_required",
                "detail": (
                    "The retained replay candidate could not be read; see the "
                    "read_failed OS error in reason. Relaunch the task, or "
                    "reject again once a transient sharing lock clears."
                ),
            }
        return refused_report

    launch_request_id: str | None = None
    # NF-2026-02870: only the provider-free replay may start from here.  The
    # grant is re-read before launch, and ``_provider_free_replay_launch`` keeps
    # the launcher's provider fall-through from running inside this call.
    grant_refusal = _replay_grant_refusal(task_id)
    if grant_refusal is not None:
        refusal = f"launch_refused:{grant_refusal}"
    else:
        try:
            core.scrub_coordinator_capability_from_environment()
            launched = _provider_free_replay_launch(task_id)
            launch_request_id = str(launched.get("request_id") or "") or None
            if (
                launched.get("ok") is True
                and launched.get("provider_launched") is False
                and launch_request_id
            ):
                return report(
                    f"validation_only_replay_started:{category}",
                    succeeded=True,
                    request_id=launch_request_id,
                )
            refusal = f"launch_refused:{_replay_launch_refusal_cause(launched)}"
        except Exception as exc:  # noqa: BLE001 -- the committed reject must still reply
            refusal = f"launch_raised:{type(exc).__name__}"
    try:
        undone = _undo_infra_reject_replay(task_id, preimage=preimage)
    except Exception as exc:  # noqa: BLE001 -- the committed reject must still reply
        undone = {"ok": False, "stderr": type(exc).__name__}
    if undone.get("ok") is not True:
        refusal += f";restore_refused:{undone.get('stderr') or ''}"
    return report(refusal, request_id=launch_request_id)


def load_flake_validation_replay(task_id: str, category: str) -> dict[str, Any]:
    """Start the validation-only replay of a proven load flake (NF-2026-02718).

    ``validation_auto_rework`` calls this after its pinned ``category`` reject
    committed, outside the lifecycle lock like its auto-return relaunch. It is
    the replay an infrastructure reject starts, with its one-shot and
    per-failure refusals, and reports the same record.
    """
    card, error = core._live_card(task_id)
    if error or card is None:
        return {
            "attempted": False,
            "succeeded": False,
            "reason": "load_flake_replay_card_unreadable",
            "request_id": None,
        }
    return _automatic_validation_replay(
        task_id,
        category,
        card,
        feedback_reason=(
            "Automatic validation-only replay: every failing test passed when "
            "rerun alone on this candidate (load_sensitive_flake)"
        ),
    )


# An assignment, never a call: reading the module here would execute the launcher stack
# while the server loads (NF-2026-01988); _DeferredModule keeps what was assigned first.
validation_auto_rework.load_flake_replay_entry = load_flake_validation_replay


@mcp.tool()
@_serialize_task_lifecycle_write
def aiworkhub_task_recover_blocked_rework(
    task_id: str,
    feedback_reason: str = "",
    validation_only_replay: bool = False,
    clean_root_if_predecessor_missing: bool = False,
    validation_amendment: list[str] | None = None,
    scope_rejection_resolved: bool = False,
    allowed_writes_amendment: list[str] | None = None,
    validation_amendment_mode: str = "append",
    validation_roles_amendment: list[str] | None = None,
) -> dict[str, Any]:
    """Recover one exact blocked task through the canonical transaction.

    ``scope_rejection_resolved`` is the manager's explicit, audited clean-root
    resolution of a ``scope_rejected`` card; it requires ``feedback_reason``.
    A ``feedback_reason`` over 8000 UTF-8 bytes is refused with
    ``feedback_reason_too_large:<bytes>><cap>``; it is never truncated.

    When the core result's ``stdout`` parses to a card dict the reply is the
    shared ``_lifecycle_receipt`` projection
    (``aiworkhub.recover_blocked_rework_receipt.v1``, ``include_card="none"``):
    task_id/status/worker_status plus ``card_sha256``/``card_bytes`` from the
    canonical ``_card_identity`` (the same basis as ``aiworkhub_task_show``),
    the card's runner/recovery_epoch/recovery_predecessor when present, a
    ``detail_request`` for ``aiworkhub_task_show``, and every extra top-level
    key the core call attached -- never the whole recovered card
    (NF-2026-01566).  ``command`` is never echoed: its argv carries
    ``feedback_reason`` (up to 8000 bytes).  A not-ok or card-less result is
    returned unchanged minus the argv echo, so error text is never hidden.

    Args:
        task_id: Id of the blocked card to recover.
        feedback_reason: Manager feedback for the rework, at most 8000 UTF-8 bytes (longer is refused, never truncated); required with scope_rejection_resolved. Default empty.
        validation_only_replay: Set true to authorize a validation-only replay of the retained candidate; refused unless the retained predecessor has a request id and changed-path hashes. Default false.
        clean_root_if_predecessor_missing: Set true to recover from a clean root when the hash-pinned predecessor workspace was removed; not combinable with validation_only_replay. Default false.
        validation_amendment: Validation commands to amend the recovered card with, checked by the same rules as validation on aiworkhub_task_create, e.g. pytest -q tests/test_target.py; omit for no amendment.
        scope_rejection_resolved: Set true to record the manager's audited clean-root resolution of a scope_rejected card; requires feedback_reason and is not combinable with validation_only_replay. Default false.
        allowed_writes_amendment: Repo-relative paths to add to the card's allowed_writes (add-only, reject_review's path rules), e.g. tests/test_target.py; refused with validation_only_replay; omit for no amendment.
        validation_amendment_mode: How validation_amendment changes the card's validation: append (default, add new deduplicated commands), replace (the amendment becomes the whole list) or remove (drop each listed command, which must exactly equal an existing one, else validation_amendment_remove_unknown, plus its role); the result must keep the work_kind role gate (e.g. bugfix needs reproduction and regression) and not be empty; anything else is refused with validation_amendment_mode_invalid.
        validation_roles_amendment: Roles for a replace, one per validation_amendment command in the same order (each a quality_evidence validation role such as reproduction, regression or generic); required when the card carries validation_roles and refused with validation_amendment_roles_invalid outside replace or when misaligned.
    """

    kwargs: dict[str, Any] = {
        "feedback_reason": feedback_reason,
        "validation_only_replay": bool(validation_only_replay),
        "clean_root_if_predecessor_missing": bool(
            clean_root_if_predecessor_missing
        ),
    }
    if scope_rejection_resolved:
        kwargs["scope_rejection_resolved"] = True
    if validation_amendment is not None:
        kwargs["validation_amendment"] = validation_amendment
    if allowed_writes_amendment:
        kwargs["allowed_writes_amendment"] = allowed_writes_amendment
    if validation_amendment_mode != "append":
        kwargs["validation_amendment_mode"] = validation_amendment_mode
    if validation_roles_amendment is not None:
        kwargs["validation_roles_amendment"] = validation_roles_amendment
    result = core.recover_blocked_rework(task_id, **kwargs)
    card = _envelope_card(result)
    extra: dict[str, Any] = {
        key: card[key]
        for key in ("runner", "recovery_epoch", "recovery_predecessor")
        if card and key in card
    }
    # NF-2026-02704: reported only when the clean root was derived from a
    # no-candidate predecessor; an explicit flag keeps its current reply.
    authorization = card.get("clean_root_recovery_authorization") if card else None
    derivation = (
        authorization.get("clean_root_derivation")
        if isinstance(authorization, dict)
        else None
    )
    if isinstance(derivation, str) and derivation:
        extra["clean_root"] = derivation
    extra["detail_request"] = {
        "tool": "aiworkhub_task_show",
        "task_id": task_id,
        "detail": "full",
    }
    return _lifecycle_receipt(
        result,
        schema_id="aiworkhub.recover_blocked_rework_receipt.v1",
        task_id=task_id,
        include_card="none",
        extra=extra,
    )


def _retry_terminal_receipt(
    *,
    task_id: str,
    request_id: str,
    terminal_substatus: str,
    reason: str,
    include_card: str,
) -> Any:
    """The single-card retry receipt; the batch runs it once per item."""

    return _lifecycle_receipt(
        core.retry_terminal_task(
            task_id=task_id,
            request_id=request_id,
            terminal_substatus=terminal_substatus,
            reason=reason,
        ),
        schema_id="aiworkhub.retry_terminal_receipt.v1",
        task_id=task_id,
        include_card=include_card,
    )


# NF-2026-02537: not wrapped in @_serialize_task_lifecycle_write.  The
# single-card path takes that lock for its whole write exactly as the decorator
# did; the batch takes it per item and releases it before any relaunch
# (NF-2026-02573: a launch never runs under the lifecycle lock).
@mcp.tool()
def aiworkhub_task_retry_terminal(
    task_id: str = "",
    request_id: str = "",
    terminal_substatus: str = "",
    reason: str = "",
    include_card: CardInclude = "none",
    items: list[dict[str, Any]] | None = None,
    relaunch: bool = False,
) -> dict[str, Any]:
    """COORDINATOR WRITE: retry one exact operational terminal episode.

    Only blocked cancelled/timed-out/launch/worker/process/liveness failures
    are eligible.  The exact prior request id and substatus are mandatory;
    semantic validation/review failures remain on their established review
    workflow.  The same task ID is requeued and its append-only audit history
    is preserved.

    Replies with a receipt (``aiworkhub.retry_terminal_receipt.v1``): task_id,
    status, worker_status, card_sha256/card_bytes, and every server-derived
    key the transition attached -- ``retried_request_id``,
    ``terminal_substatus``, ``request_linkage``, ``workspace_retention``,
    ``idempotent``. One measured call echoed the whole requeued card at 67,395
    chars, review_feedback and rework_predecessor included (NF-2026-01447);
    ``include_card`` = none (default) | summary | full brings it back.

    Batch (NF-2026-02537): pass ``items`` instead of the three single-card
    arguments -- giving both, or neither, is refused by name.  Up to 25
    distinct task ids; a bad shape (non-list, empty, over 25, duplicate task
    id, missing or unknown field) is refused before any item runs.  Replies
    ``aiworkhub.retry_terminal_batch.v1`` with ``items`` (one row per item in
    input order: the single-card receipt, or ``{task_id, ok: false, error}``
    carrying the single-card refusal, cut to 500 chars), ``count`` and ``ok_count``; one
    bad item never fails the others.  ``relaunch=true`` then launches every
    requeued item through the same path as ``aiworkhub_agent_launch_task``
    with the derived launch identity (both launch gates still apply); each
    row's ``launch`` carries the launch request_id or its refusal, and a
    refused launch never undoes that item's requeue.

    Args:
        task_id: Id of the blocked card to requeue; leave empty when passing items.
        request_id: Exact launch request id of the blocked episode being retried, at most 120 characters; leave empty when passing items.
        terminal_substatus: The card's current terminal substatus; one of cancelled, timed_out, output_budget_exceeded, launch_failed, worker_failed, finalize_failed, process_lost or liveness_lost; leave empty when passing items.
        reason: Why the episode is retried, cut to 500 characters; default empty. Applies to every item of a batch.
        include_card: Card view to attach to the receipt: none (default), summary (baselines and evidence folded) or full (the exact post-transition card).
        items: Batch form instead of task_id/request_id/terminal_substatus: 1 to 25 objects, each exactly {task_id, request_id, terminal_substatus}, with distinct task ids; omit for the single-card call.
        relaunch: With items only: true launches every requeued item with the derived launch identity after all retries ran; default false.
    """

    refusal = _include_card_refusal(include_card)
    if refusal is not None:
        return refusal
    from . import retry_terminal_batch

    refusal = retry_terminal_batch.target_refusal(
        task_id=task_id,
        request_id=request_id,
        terminal_substatus=terminal_substatus,
        items=items,
        relaunch=relaunch,
    )
    if refusal is not None:
        return refusal
    if items is None:
        with _TASK_LIFECYCLE_WRITE_LOCK:
            return _retry_terminal_receipt(
                task_id=task_id,
                request_id=request_id,
                terminal_substatus=terminal_substatus,
                reason=reason,
                include_card=include_card,
            )

    def retry_one(item: Mapping[str, Any]) -> Any:
        return _retry_terminal_receipt(
            task_id=str(item["task_id"]),
            request_id=str(item["request_id"]),
            terminal_substatus=str(item["terminal_substatus"]),
            reason=reason,
            include_card=include_card,
        )

    def launch_one(launch_task_id: str) -> dict[str, Any]:
        # No runner/adapter/model: the launch identity is derived from the card.
        return _relaunch_launch_reply(launch_task_id, None)

    return retry_terminal_batch.run_batch(
        items,
        retry_one=retry_one,
        lifecycle_lock=_TASK_LIFECYCLE_WRITE_LOCK,
        launch_one=launch_one if bool(relaunch) else None,
    )


@mcp.tool()
@_serialize_task_lifecycle_write
def aiworkhub_task_reroute_launch_identity(
    task_id: str,
    from_runner: str,
    to_runner: str,
    to_adapter_id: str,
    to_model: str,
    reason: str = "",
    topic: str | None = None,
    include_card: CardInclude = "none",
) -> dict[str, Any]:
    """COORDINATOR WRITE: explicitly reroute one pending retry launch identity.

    Replies with a receipt (``aiworkhub.reroute_launch_identity_receipt.v1``):
    task_id, status, worker_status, card_sha256/card_bytes, and every
    server-derived key the reroute attached (from_runner, to_runner, to_model,
    refusal and authorization receipts). The whole post-reroute card measured
    55,156 chars (NF-2026-00500); ``include_card`` = none (default) | summary |
    full brings it back.

    Args:
        task_id: Id of the pending, unclaimed card whose launch identity is rerouted; any other state is refused with reroute_not_pending_unclaimed.
        from_runner: Runner the card is pinned to now; a different value is refused with reroute_from_identity_mismatch.
        to_runner: Runner to route the card to; with to_adapter_id and to_model it must name one enabled, available workforce route whose risk limit covers the card's risk tier.
        to_adapter_id: Adapter id of the replacement route, paired with to_runner.
        to_model: Model of the replacement route; it must equal the model the workforce catalog lists for that runner and adapter.
        reason: Why the reroute is needed, recorded in the audit receipt and cut to 500 characters; some reroute paths are refused without one. Default empty.
        topic: Topic the card is expected to be in; a different live topic is refused. Omit to skip the check.
        include_card: Card view to attach to the receipt: none (default), summary (baselines and evidence folded) or full (the exact post-transition card).
    """

    refusal = _include_card_refusal(include_card)
    if refusal is not None:
        return refusal
    return _lifecycle_receipt(
        core.reroute_launch_identity(
            task_id=task_id,
            from_runner=from_runner,
            to_runner=to_runner,
            to_adapter_id=to_adapter_id,
            to_model=to_model,
            reason=reason,
            topic=topic,
        ),
        schema_id="aiworkhub.reroute_launch_identity_receipt.v1",
        task_id=task_id,
        include_card=include_card,
    )


@mcp.tool()
@_serialize_task_lifecycle_write
def aiworkhub_task_archive(
    task_id: str = "",
    reason: str = "",
    task_ids: list[str] | None = None,
    status: str | None = None,
    topic: str | None = None,
    older_than_hours: float | None = None,
    task_id_prefix: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """COORDINATOR WRITE: archive stale non-processing tasks atomically
    (archived_at + card_json + an ``archived`` task_events row each). Runs the
    full coordinator-capability write gate per item -- use this instead of
    patching SQLite. For an active/orphaned card use supersede.

    Targets: one ``task_id``, ``task_ids`` (<= 200), or a selector
    (``status``/``topic``/``older_than_hours``/``task_id_prefix``, conjunctive).
    ``dry_run=True`` previews the exact ids (and the processing cards that
    would be refused) without writing. Replies with per-id receipts
    ``{task_id, ok, status_after, error?}``; one refusal never hides the rest.

    Args:
        task_id: Id of a single card to archive; omit when passing task_ids or a selector.
        reason: Why the cards are archived, recorded with each audit event; default empty.
        task_ids: Explicit list of card ids to archive, at most 200; merged with task_id and de-duplicated, and not combinable with a selector.
        status: Selector: only archive cards whose status equals this value; all selectors given must match.
        topic: Selector: only archive cards with exactly this topic.
        older_than_hours: Selector: only archive cards last updated at least this many hours ago.
        task_id_prefix: Selector: only archive cards whose id starts with this prefix.
        dry_run: Set true to list the exact ids that would be archived, and the processing cards that would be refused, without writing; default false.
    """

    return _archive_many(
        tool="aiworkhub_task_archive",
        task_id=task_id,
        task_ids=task_ids,
        status=status,
        topic=topic,
        older_than_hours=older_than_hours,
        task_id_prefix=task_id_prefix,
        dry_run=dry_run,
        archive_one=lambda candidate: core.archive_task(task_id=candidate, reason=reason),
    )


@mcp.tool()
@_serialize_task_lifecycle_write
def aiworkhub_manager_reconcile_dead_processing(
    task_id: str,
    request_id: str,
    claim_epoch: int,
) -> dict[str, Any]:
    """MANAGER WRITE: reconcile one exact authenticated dead blocked claim.

    Args:
        task_id: Id of the blocked card whose worker claim is dead.
        request_id: Launch request id of the worker that held the dead claim; blank is refused with reconcile_identity_invalid, and a request still finalizing with reconcile_failed:process_finalizing.
        claim_epoch: Epoch of the dead claim, a positive integer; anything else is refused with reconcile_identity_invalid.
    """

    return core.reconcile_dead_processing_task(
        task_id=task_id, request_id=request_id, claim_epoch=claim_epoch
    )


@mcp.tool()
@_serialize_task_lifecycle_write
def aiworkhub_task_supersede(
    task_id: str,
    reason: str = "",
    by: str = "",
    include_card: CardInclude = "none",
    continue_capped: bool = False,
) -> dict[str, Any]:
    """COORDINATOR WRITE: supersede a stale/active task with a replacement.

    Archives the card as ``superseded`` (allowed even from processing) and
    records the optional replacement task id via ``by``. Full coordinator-
    capability gate; atomic; no direct SQLite patching.

    Replies with a receipt (``aiworkhub.task_supersede_receipt.v1``): task_id,
    status, card_sha256/card_bytes plus any server-derived keys the core call
    attached. ``include_card`` = none (default) | summary (baselines and
    evidence folded) | full (the exact post-transition card).

    Args:
        task_id: Id of the stale or active card to supersede; allowed even while it is processing.
        reason: Why the card is being superseded, recorded with the audit event; default empty.
        by: Id of the replacement task, recorded as superseded_by; it must be an existing task other than task_id and must not create a dependency cycle. Omit for none. With continue_capped it names the successor to create instead.
        include_card: Card view to attach to the receipt: none (default), summary (baselines and evidence folded) or full (the exact post-transition card).
        continue_capped: When true, task_id must be a pending card stopped by the reject depth cap whose rework predecessor has a verified sealed delta; a pending successor with the same contract (id by, else <task_id>-c<N>) is created, inherits that delta and the reason as rework feedback, and then supersedes task_id. The reply gains continuation {successor_task_id, predecessor_request_id, delta_digest}; the successor is not launched. Default false leaves the call unchanged.
    """

    refusal = _include_card_refusal(include_card)
    if refusal is not None:
        return refusal
    if not continue_capped:
        return _lifecycle_receipt(
            core.supersede_task(task_id=task_id, reason=reason, by=by),
            schema_id="aiworkhub.task_supersede_receipt.v1",
            task_id=task_id,
            include_card=include_card,
        )
    try:
        outcome = core.continue_capped_task(task_id=task_id, reason=reason, by=by)
    except ValueError as exc:
        from . import server_ext

        return {
            "schema_id": "aiworkhub.task_supersede_receipt.v1",
            "ok": False,
            "task_id": task_id,
            "error": str(exc),
            # NF-2026-02871: an already-continued card names its successor.
            **server_ext.continuation_refusal_fields(exc),
        }
    return _lifecycle_receipt(
        outcome,
        schema_id="aiworkhub.task_supersede_receipt.v1",
        task_id=task_id,
        include_card=include_card,
    )


@mcp.tool()
@_serialize_task_lifecycle_write
def aiworkhub_manager_task_archive(
    task_id: str = "",
    reason: str = "",
    task_ids: list[str] | None = None,
    status: str | None = None,
    topic: str | None = None,
    older_than_hours: float | None = None,
    task_id_prefix: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """MANAGER WRITE: archive non-processing cards without deleting audit history.

    Targets: one ``task_id``, ``task_ids`` (<= 200), or a selector
    (``status``/``topic``/``older_than_hours``/``task_id_prefix``, conjunctive).
    ``dry_run=True`` previews the exact ids (and the processing cards that
    would be refused) without writing. Same write gate and verified manager
    actor per item, one audit event per task, per-id receipts
    ``{task_id, ok, status_after, error?}``.

    Args:
        task_id: Id of a single card to archive; omit when passing task_ids or a selector.
        reason: Why the cards are archived, recorded with each audit event; default empty.
        task_ids: Explicit list of card ids to archive, at most 200; merged with task_id and de-duplicated, and not combinable with a selector.
        status: Selector: only archive cards whose status equals this value; all selectors given must match.
        topic: Selector: only archive cards with exactly this topic.
        older_than_hours: Selector: only archive cards last updated at least this many hours ago.
        task_id_prefix: Selector: only archive cards whose id starts with this prefix.
        dry_run: Set true to list the exact ids that would be archived, and the processing cards that would be refused, without writing; default false.
    """

    return aiworkhub_task_archive(
        task_id=task_id,
        reason=reason,
        task_ids=task_ids,
        status=status,
        topic=topic,
        older_than_hours=older_than_hours,
        task_id_prefix=task_id_prefix,
        dry_run=dry_run,
    )


@mcp.tool()
@_serialize_task_lifecycle_write
def aiworkhub_manager_task_supersede(
    task_id: str,
    reason: str = "",
    by: str = "",
    include_card: CardInclude = "none",
    continue_capped: bool = False,
) -> dict[str, Any]:
    """MANAGER WRITE: supersede an orphaned active card while preserving audit history.

    Args:
        task_id: Id of the orphaned active card to supersede; allowed even while it is processing.
        reason: Why the card is being superseded, recorded with the audit event; default empty.
        by: Id of the replacement task, recorded as superseded_by; omit for none.
        include_card: Card view to attach to the receipt: none (default), summary or full.
        continue_capped: When true, creates the capped successor instead of superseding outright.
    """

    return aiworkhub_task_supersede(
        task_id=task_id,
        reason=reason,
        by=by,
        include_card=include_card,
        continue_capped=continue_capped,
    )


@mcp.tool()
def aiworkhub_task_collision_guard(print_json: bool = True) -> dict[str, Any]:
    """Run the task collision guard for active cards.

    Args:
        print_json: Append the full collision scan result as JSON after the summary lines; default true.
    """

    return core.collision_guard(print_json=print_json)


@mcp.tool()
def aiworkhub_task_usage_report(
    runner: str | None = None,
    topic: str | None = None,
    status: str | None = None,
    full: bool = False,
) -> dict[str, Any]:
    """Return task usage report, optionally filtered.

    ``full=True`` returns the core usage-report payload exactly as
    before.  The default keeps every other top-level key verbatim
    (schema_id, record_count, ``*_observed_records``,
    ``*_unknown_records``, ...) and replaces ``stdout`` with a bounded
    summary: a header line, one line per runner (records, observed
    total_tokens sum, observed cost_usd sum, usage-unknown count) and then
    the top 20 records by observed total_tokens in the existing pipe
    format, beside ``detail_omitted`` (fingerprint of the full stdout) and
    a ``detail_request`` naming the full call (NF-2026-01830).  Error and
    no-records results pass through untouched.

    Args:
        runner: Only report usage by this runner; omit for all runners.
        topic: Only report usage for this topic; omit for all topics.
        status: Only report usage recorded with this task status; omit for all statuses.
        full: True returns the raw core report; default False replaces stdout with a bounded summary.
    """
    records: list[dict[str, Any]] = []
    result = core.usage_report(
        runner=runner,
        topic=topic,
        status=status,
        records_out=records,
    )
    if full or not isinstance(result, dict) or not result.get("ok") or "record_count" not in result:
        return result
    summary_lines = ["=== Task Usage Report ==="]
    runner_stats: dict[str, dict[str, Any]] = {}
    for rec in records:
        stats = runner_stats.setdefault(
            str(rec.get("runner", "?")),
            {"records": 0, "tokens": 0, "cost": 0.0, "usage_unknown": 0},
        )
        stats["records"] += 1
        if bool(rec.get("usage_observed")):
            stats["tokens"] += int(rec.get("total_tokens") or 0)
        else:
            stats["usage_unknown"] += 1
        if bool(rec.get("cost_observed")):
            stats["cost"] += float(rec.get("cost_usd") or 0.0)
    for name in sorted(runner_stats):
        stats = runner_stats[name]
        summary_lines.append(
            f"runner={name} | records={stats['records']} | tokens={stats['tokens']} | "
            f"cost=${stats['cost']:.4f} | usage_unknown={stats['usage_unknown']}"
        )

    def _observed_tokens(rec: dict[str, Any]) -> int:
        return int(rec.get("total_tokens") or 0) if bool(rec.get("usage_observed")) else -1

    top = sorted(records, key=_observed_tokens, reverse=True)[:20]
    for rec in top:
        usage_is_observed = bool(rec.get("usage_observed"))
        cost_is_observed = bool(rec.get("cost_observed"))
        tokens = str(int(rec.get("total_tokens") or 0)) if usage_is_observed else "unknown"
        input_tokens = str(int(rec.get("input_tokens") or 0)) if usage_is_observed else "unknown"
        output_tokens = str(int(rec.get("output_tokens") or 0)) if usage_is_observed else "unknown"
        cost = f"${float(rec.get('cost_usd') or 0.0):.4f}" if cost_is_observed else "unknown"
        summary_lines.append(
            f"{rec.get('task_id')} | runner={rec.get('runner', '?')} | topic={rec.get('topic', '?')} | "
            f"records={int(rec.get('records') or 1)} | tokens={tokens} | "
            f"in={input_tokens} out={output_tokens} | cost={cost} | "
            f"usage_observed={str(usage_is_observed).lower()} "
            f"cost_observed={str(cost_is_observed).lower()} "
            f"telemetry_reason={rec.get('telemetry_reason') or '-'}"
        )
    bounded = dict(result)
    bounded["stdout"] = "\n".join(summary_lines)
    bounded["detail_omitted"] = _serialized_fingerprint(str(result.get("stdout") or ""))
    bounded["detail_request"] = {
        "tool": "aiworkhub_task_usage_report",
        "full": True,
    }
    return bounded


@_write_gated_tool()
def aiworkhub_task_export_jsonl() -> dict[str, Any]:
    """Write-gated: export SQLite task queue back to JSONL manifest."""

    return core.export_jsonl()


@mcp.tool()
def aiworkhub_task_audit_log_read(max_entries: int = 100) -> dict[str, Any]:
    """Read-only: inspect write-gate audit log summaries.

    Returns counts by tool/action and the last N audit entries.
    Never writes, never enables writes, never launches processes.
    All authority flags are preserved false.

    Args:
        max_entries: Number of most recent log entries to return in last_entries; default 100, 0 or less returns none. Counts always cover the whole log.
    """

    return core.read_audit_log(max_entries=max_entries)


def _review_checklist_reply(
    task_ids: list[str] | None, batch_label: str | None
) -> dict[str, Any]:
    """The topic/runner-grouped review checklist reply (NF-2026-00977: one body).

    aiworkhub_review_packet(view="checklist") and its deprecated alias
    aiworkhub_task_review_summarize both return exactly this reply, so the
    alias stays byte-identical to its pre-fold reply, ``server_tool`` included.
    """

    result = review_summarizer.summarize_review_queue()
    if task_ids:
        filtered_checklist = [
            c for c in result.get("codex_review_checklist", [])
            if c.get("task_id") in task_ids
        ]
        result["codex_review_checklist"] = filtered_checklist
        result["filtered_by_task_ids"] = True
        result["requested_task_ids"] = task_ids
    if batch_label:
        result["batch_label"] = batch_label
    result["server_tool"] = "aiworkhub_task_review_summarize"
    result["contract"] = "B111_v1_readonly_server_wiring"
    return result


@mcp.tool()
def aiworkhub_task_review_summarize(
    task_ids: list[str] | None = None,
    batch_label: str | None = None,
) -> dict[str, Any]:
    """READ-ONLY: Deprecated alias of aiworkhub_review_packet(view=checklist); call that instead.

    Folded by NF-2026-00977 and removed in 0.14.0: aiworkhub_review_packet now
    owns the review question, and view=checklist returns this reply unchanged
    (grouped tasks, validation commands, allowed_writes counts and the
    Codex-ready review checklist). Callable by exact name, unlisted on the
    manager profile.

    FROZEN INPUT SCHEMA — no write-gate toggle, no mutation parameters.
    Never calls taskctl done/review/start/auto-pickup/add-card.
    Never mutates queue or audit state.
    Never launches agents or model processes.
    Writes remain default-off regardless of input values.

    Args:
        task_ids: Only keep these task ids in codex_review_checklist; omit to keep every task waiting in the review queue.
        batch_label: Free-text label echoed back as batch_label in the reply; it does not filter anything.
    """

    return _review_checklist_reply(task_ids, batch_label)


_CODEX_HANDOFF_FORMATS = ("json", "markdown")


@mcp.tool()
def aiworkhub_task_codex_handoff(
    task_ids: list[str] | None = None,
    batch_label: str | None = None,
    format: str = "json",
) -> dict[str, Any]:
    """READ-ONLY: Codex-ready HANDOFF report for review-queue tasks.

    Use this for the handoff as JSON, or with format=markdown for the same
    report plus a deterministic ``markdown`` field (a compact review packet);
    use aiworkhub_review_packet for one candidate's full review evidence.

    For each task waiting on Codex review, summarizes task_id, runner, topic,
    allowed_writes, validation commands, derived risks, commit-hygiene status,
    and a scoped stage/finalize command list — WITHOUT mutating the parent
    task queue.

    FROZEN READ-ONLY CONTRACT — no write-gate toggle, no mutation parameters.
    Never calls taskctl done/review/start/auto-pickup/add-card.
    Never mutates queue or audit state. Never launches agents or processes.
    Writes remain default-off regardless of input values.

    Args:
        task_ids: Only report these task ids; omit for every task waiting in the review queue.
        batch_label: Free-text label echoed back as batch_label in the reply; it does not filter anything.
        format: json (default) for the report alone, or markdown to add the rendered markdown and markdown_contract fields; any other value is refused.
    """

    if format not in _CODEX_HANDOFF_FORMATS:
        return {
            "ok": False,
            "error": "unknown_format",
            "format": str(format)[:32],
            "accepted": list(_CODEX_HANDOFF_FORMATS),
        }
    build = (
        review_summarizer.build_codex_handoff_markdown_report
        if format == "markdown"
        else review_summarizer.build_codex_handoff_report
    )
    result = build(task_ids=task_ids, batch_label=batch_label)
    result["server_tool"] = "aiworkhub_task_codex_handoff"
    return result


@mcp.tool()
def aiworkhub_task_codex_handoff_markdown(
    task_ids: list[str] | None = None,
    batch_label: str | None = None,
) -> dict[str, Any]:
    """READ-ONLY: Deprecated alias of aiworkhub_task_codex_handoff(format=markdown); call that instead.

    Kept one release (NF-2026-02270). It returns the aiworkhub_task_codex_handoff
    format=markdown reply unchanged except server_tool, plus deprecated_alias_of
    naming aiworkhub_task_codex_handoff. Never mutates queue or audit state.

    Args:
        task_ids: Only report these task ids; omit for every task waiting in the review queue.
        batch_label: Free-text label echoed back as batch_label in the reply; it does not filter anything.
    """

    result = aiworkhub_task_codex_handoff(
        task_ids=task_ids, batch_label=batch_label, format="markdown"
    )
    return _tool_metadata.deprecated_alias_reply("aiworkhub_task_codex_handoff_markdown", result)


@mcp.tool()
def aiworkhub_supervisor_loop_status(
    task_id: str,
    runner: str | None = None,
    topic: str | None = None,
    supervisor_request_id: str | None = None,
    previous_snapshot: dict[str, Any] | None = None,
    reported_validation_verdict: str | None = None,
) -> dict[str, Any]:
    """READ-ONLY: derive supervisor_state + error taxonomy for a task_id.

    Use this for the derived supervisor state and error class of one task; use
    aiworkhub_agent_task_status for the raw launched request and its card.

    Implements the B08 contract's 7-step derivation over the LIVE queue
    (task_mcp_supervisor_loop_status_tool_b08_v1.json): fetch_status via
    core.show_task, then runner_topic_mismatch / missing_artifact /
    collision / stale_task / failed_validation checks, falling through to a
    read-only lifecycle_state -> supervisor_state mapping when none trip.

    FROZEN READ-ONLY CONTRACT -- no write-gate toggle, no mutation
    parameters. Never calls taskctl done/review/start/auto-pickup/add-card.
    Never mutates queue or audit state. Never launches agents or processes.
    Writes remain default-off regardless of input values.

    Args:
        task_id: Id of the task card to derive the supervisor state for; an unknown id returns state not_found.
        runner: Runner to check against the runner/topic allowlist for review; the check runs when runner or topic is given, and a mismatch blocks the reply.
        topic: Topic to check against the runner/topic allowlist for review; omit both runner and topic to skip the check.
        supervisor_request_id: Caller correlation id echoed back in the reply; omit if you have none.
        previous_snapshot: Earlier card snapshot as {status, worker_status}; if the live card differs the reply is blocked as stale_task. Omit to skip the check.
        reported_validation_verdict: Validation verdict you observed elsewhere; only failed matters and blocks the reply as failed_validation. This tool never runs validation.
    """

    return core.supervisor_loop_status(
        task_id=task_id,
        runner=runner,
        topic=topic,
        supervisor_request_id=supervisor_request_id,
        previous_snapshot=previous_snapshot,
        reported_validation_verdict=reported_validation_verdict,
    )


# B107: wire the read-only CLI adapter plan/audit/report tools (B106 contract).
# register() only binds three already read-only functions -- it appends no
# audit entry, mutates no queue state, and launches no process; the write
# gate stays off by default and this call cannot turn it on.
cli_adapter_readonly_tool.register(mcp)


# ---------------------------------------------------------------------------
# B615: native VS Code dashboard tools. These three MCP methods delegate to
# the existing read-only dashboard builders and expose no mutation primitive.
# ---------------------------------------------------------------------------
dashboard_mcp_app.register(mcp)


# ---------------------------------------------------------------------------
# B821: AIWorkHub agent tool-instruction activation (read-only-first MCP tools).
# Binds to the server's active core.repo_root(); never accepts a caller-selected
# repository path.  Write mode requires both the explicit write flag AND the
# parent write gate (AIWORKHUB_ALLOW_WRITES=1).
# ---------------------------------------------------------------------------
agent_tool_instruction_mcp.register(mcp)


# ---------------------------------------------------------------------------
# B252: read-only launch-queue contract/persist views (B119 module pair).
#
# launch_queue_contract.py and launch_queue_persist.py are NOT in this task's
# allowed_writes, so they stay untouched; these three tools import and call
# their existing pure functions directly, mirroring the B106
# cli_adapter_readonly_tool pattern (validated dry-run view + read-only audit
# summary) without adding a register()-style helper to either source module.
#
# Hard invariants preserved unchanged:
#   * launch_queue_contract.launch_enabled() stays hardcoded False and
#     LAUNCH_IMPLEMENTED stays a constant False -- neither is env-toggled.
#   * describe_intent is always called with audit=False (the only other value,
#     True, is refused by the contract itself with LaunchDisabledError).
#   * audit_summary_readonly delegates to launch_queue_persist.read_persisted_log,
#     a read-only, non-creating file read -- it never calls persist_transition
#     or persist_intent (the only write path in that module), so this tool
#     writes nothing regardless of AIWORKHUB_ALLOW_WRITES.
# ---------------------------------------------------------------------------

def _launch_queue_authority_flags() -> dict[str, bool]:
    """Read-only authority flags for the B252 launch-queue tools.

    Every flag stays False; ``write_gate_enabled`` mirrors the parent
    write-gate env state for information only -- none of these three tools
    write anything themselves, so the gate value never grants a write path
    here.
    """

    return {
        "process_launch": False,
        "process_launch_authority": False,
        "agent_launch": False,
        "shell_invocation": False,
        "queue_write": False,
        "audit_write": False,
        "workflow_switch": launch_queue_contract.WORKFLOW_SWITCH_ENABLED,
        "write_gate_enabled": core.writes_allowed(),
    }


@mcp.tool()
def aiworkhub_launch_queue_describe_readonly(
    task_id: str,
    runner: str,
    topic: str,
    adapter_id: str,
    argv_template: list[str] | None = None,
    priority: str = "normal",
) -> dict[str, Any]:
    """READ-ONLY: describe a launch INTENT via the disabled B119 launch_queue_contract.

    Builds a pure ``LaunchRequest`` (``enqueue_intent``) and returns
    ``describe_intent``'s dry-run intent + gate evaluation as data.
    ``describe_intent`` is always invoked with ``audit=False`` here (the only
    other value the contract accepts, ``True``, raises ``LaunchDisabledError``
    rather than writing anything -- this tool never passes it). ``launch_enabled()``
    stays hardcoded False and ``LAUNCH_IMPLEMENTED`` stays False regardless of
    any env flag; no launcher exists in the code path this tool reaches, so it
    can never start a process.

    FROZEN READ-ONLY CONTRACT -- no write-gate toggle, no audit parameter.
    Never mutates queue or audit state. Never launches agents or processes.

    Args:
        task_id: Id of the task card the launch intent is for.
        runner: Runner the launch intent is for, e.g. claude or codex.
        topic: Topic of the task card the launch intent is for.
        adapter_id: Launch adapter to describe, one of claude_cli, codex_cli or deepseek_manual; any other value is reported as unknown_adapter in blocked_reason.
        argv_template: Argument template recorded on the intent as data only; nothing is executed. Omit for none.
        priority: Priority label recorded on the intent; default normal.
    """

    request = launch_queue_contract.enqueue_intent(
        task_id=task_id,
        runner=runner,
        topic=topic,
        adapter_id=adapter_id,
        argv_template=argv_template,
        priority=priority,
    )
    result = launch_queue_contract.describe_intent(request, audit=False)
    result["readonly"] = True
    result["authority_flags"].update(_launch_queue_authority_flags())
    result["server_tool"] = "aiworkhub_launch_queue_describe_readonly"
    return result


@mcp.tool()
def aiworkhub_launch_queue_evaluate_readonly(
    task_id: str,
    runner: str,
    topic: str,
    adapter_id: str,
    argv_template: list[str] | None = None,
    priority: str = "normal",
) -> dict[str, Any]:
    """READ-ONLY: evaluate a launch request via the disabled B119 launch_queue_contract.

    Builds a pure ``LaunchRequest`` (``enqueue_intent``) and returns
    ``evaluate_launch``'s gate-evaluation decision. ``permitted`` is always
    False: this contract has no implemented launcher, so the request stays
    ``blocked_launch_disabled`` regardless of env gate state. Writes nothing:
    no persistence call is made and no process is launched.

    FROZEN READ-ONLY CONTRACT -- no write-gate toggle, no mutation parameters.
    Never mutates queue or audit state. Never launches agents or processes.

    Args:
        task_id: Id of the task card the launch request is for.
        runner: Runner the launch request is for, e.g. claude or codex.
        topic: Topic of the task card the launch request is for.
        adapter_id: Launch adapter to evaluate, one of claude_cli, codex_cli or deepseek_manual; any other value is reported as unknown_adapter in blocked_reason.
        argv_template: Argument template recorded on the request as data only; nothing is executed. Omit for none.
        priority: Priority label recorded on the request; default normal.
    """

    request = launch_queue_contract.enqueue_intent(
        task_id=task_id,
        runner=runner,
        topic=topic,
        adapter_id=adapter_id,
        argv_template=argv_template,
        priority=priority,
    )
    decision = launch_queue_contract.evaluate_launch(request).as_dict()
    decision["readonly"] = True
    decision["authority_flags"] = _launch_queue_authority_flags()
    decision["server_tool"] = "aiworkhub_launch_queue_evaluate_readonly"
    return decision


@mcp.tool()
def aiworkhub_launch_queue_audit_summary_readonly(max_entries: int = 100) -> dict[str, Any]:
    """READ-ONLY: summarize the append-only B119 launch-queue audit JSONL log.

    Delegates to ``launch_queue_persist.read_persisted_log``, which only reads
    the log file (plain ``open(..., "r")``, and reports ``log_exists=False``
    without creating it when absent) and never writes, never enables writes,
    never launches a process. Same shape as ``aiworkhub_task_audit_log_read``:
    counts by decision/to_state plus the last N entries, and reports whether
    every persisted entry so far is ``blocked_launch_disabled`` -- the expected
    state while ``AIWORKHUB_ALLOW_LAUNCH`` / ``_ALLOW_WRITES`` stay unset
    (the default).

    FROZEN READ-ONLY CONTRACT -- no write-gate toggle, no mutation parameters.
    Never mutates queue or audit state. Never launches agents or processes.

    Args:
        max_entries: Number of most recent log entries to return in last_entries; default 100, 0 or less returns none. Counts always cover the whole log.
    """

    result = launch_queue_persist.read_persisted_log(max_entries=max_entries)
    result["readonly"] = True
    result["authority_flags"] = _launch_queue_authority_flags()
    result["server_tool"] = "aiworkhub_launch_queue_audit_summary_readonly"
    return result


@mcp.tool()
def aiworkhub_task_queue_request(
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
    """WRITE-GATED: append a disabled launch-queue request.

    This is the B286 MVP queue-request tool. It never launches a process:
    ``LAUNCH_IMPLEMENTED`` remains False in launch_queue_contract. With
    ``AIWORKHUB_ALLOW_WRITES`` unset, it appends nothing. With the write
    gate open, it appends one existing launch-queue audit record unless the
    request is idempotent or a different runner already owns an open request
    for the same task_id.

    Args:
        task_id: Id of the task card the request is for.
        runner: Runner the request is for, e.g. claude or codex; a malformed token is refused with malformed_runner.
        topic: Topic of the task card; a malformed token is refused with malformed_topic.
        adapter_id: Launch adapter, one of claude_cli, codex_cli or deepseek_manual; any other value is refused with unknown_adapter.
        model: Model name to record on the request; omit to leave it unset.
        owner_prompt: Owner prompt text to record on the request; default empty.
        argv_template: Argument template recorded on the request as data only; nothing is executed. Omit for none.
        priority: Priority label recorded on the request; default normal.
        stale_timeout_seconds: Stale timeout in seconds recorded on the request; default 7200.
        requested_at: ISO-8601 request timestamp; omit to use the current UTC time.
        request_id: Idempotency id; omit to derive one from task_id, runner and requested_at. Repeating an id that is already open appends nothing.
    """

    return core.queue_request(
        task_id=task_id,
        runner=runner,
        topic=topic,
        adapter_id=adapter_id,
        model=model,
        owner_prompt=owner_prompt,
        argv_template=argv_template,
        priority=priority,
        stale_timeout_seconds=stale_timeout_seconds,
        requested_at=requested_at,
        request_id=request_id,
    )


@mcp.tool()
def aiworkhub_task_stale_recovery_recommend(
    topic: str | None = None,
    limit: int = 200,
    scope: str = "processing",
    sample: int = 10,
) -> dict[str, Any]:
    """READ-ONLY: recommend recovery actions for stale processing tasks or blocked cards.

    scope="processing" (default) covers stale processing tasks. scope="blocked"
    triages the blocked-card queue: one recommendation per card, `limit` bounds the
    cards read (see bounds.truncated) and `sample` the rows listed per group.
    Produces recommendations only. It never calls taskctl write commands and
    never kills a process.

    Args:
        topic: Only consider cards with this topic; omit for all topics.
        limit: Maximum cards to read, default 200; with scope=blocked it is clamped to at least 1 and bounds.truncated reports when more cards matched.
        scope: processing (default) recommends actions for stale processing tasks; blocked triages blocked cards; anything else is refused with unknown_scope.
        sample: Rows listed per recommendation group when scope=blocked, default 10; unused for scope=processing.
    """

    if scope == "processing":
        return stale_recovery.build_recovery_actions(topic=topic, limit=limit)
    if scope == "blocked":
        return stale_recovery.build_blocked_triage(
            root=core.repo_root(), topic=topic, limit=limit, sample=sample,
        )
    return {"ok": False, "error": "unknown_scope", "allowed": list(stale_recovery.SCOPES)}


_COST_LEDGER_SUMMARY_TOP_N = 10
# cost_unknown_records stays beside records so an unpriced day never reads as free.
_COST_LEDGER_DAY_ROW_FIELDS = (
    "records",
    "total_tokens",
    "cost_usd",
    "cost_unknown_records",
    "cache_hit_ratio",
)
_COST_LEDGER_ROUTE_COUNTERS = (
    "matched_decided_tasks",
    "accepted_outcomes",
    "rejected_outcomes",
    "attempt_records",
    "cost_known_attempts",
    "cost_unknown_attempts",
    "total_cost_usd",
)


def _ledger_row_number(
    row: Mapping[str, Any], fields: tuple[str, ...]
) -> float | None:
    """First numeric value among ``fields``, or ``None`` when none is set.

    ``bool`` is excluded deliberately: it is an ``int`` subclass, so a
    flag would otherwise be read as the quantity 1.
    """
    for field in fields:
        value = row.get(field)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def _ledger_row_magnitude(row: Any) -> float:
    """Deterministic activity magnitude for one aggregate row.

    Real ledger rows carry ``total_tokens``; derived views may carry only
    ``records`` or ``decided_tasks``.  A present-but-zero ``total_tokens``
    is absence rather than evidence of no activity: ``model_outcomes``
    counts a decided task whose usage attempt was never observed, so the
    row reads 0 tokens beside a real ``decided_tasks`` count.  Stopping at
    the first field merely *present* ranked every such row at 0.0 and left
    the key tie-break to order them alphabetically, so the fallback
    continues past a non-positive value instead.  A row with no positive
    field ranks as zero rather than raising, so bounding never decides
    which rows exist.  This measures activity, not spend: dollars are read
    by ``_ledger_row_observed_cost``.
    """
    if not isinstance(row, Mapping):
        return 0.0
    for field in ("total_tokens", "records", "decided_tasks"):
        value = _ledger_row_number(row, (field,))
        if value is not None and value > 0:
            return value
    return 0.0


def _ledger_row_observed_cost(row: Any) -> float | None:
    """Observed dollars for one row, or ``None`` when none were reported.

    ``_aggregate`` writes ``cost_usd`` into every bucket and leaves it at
    ``0.0`` when no attempt carried a price, so the amount alone cannot
    tell a genuinely cheap bucket from an unpriced one.  The coverage
    counter beside it -- ``cost_known_records``, or ``cost_observed_tasks``
    in the model outcome matrix -- is what makes that observable.  Without
    one the ledger's own rule stands,
    ``provider_cost_absence_is_unknown_not_zero``, and this reports
    ``None`` rather than ranking absence as $0.  Any priced record makes
    the amount real; whether it priced the *whole* bucket is a separate
    question, answered by ``_ledger_row_cost_rank``.
    """
    if not isinstance(row, Mapping):
        return None
    cost = _ledger_row_number(row, ("cost_usd",))
    if cost is None:
        return None
    known = _ledger_row_number(
        row, ("cost_known_records", "cost_observed_tasks")
    )
    if known is None:
        return cost if cost > 0 else None
    return cost if known > 0 else None


def _ledger_row_cost_rank(row: Any) -> tuple[float | None, float | None]:
    """The two rank keys for one row: observed dollars, unpriced activity.

    Reading ``cost_known_records > 0`` as full coverage let a single cheap
    priced record reclassify a mostly-unpriced high-volume bucket as
    priced: it then ranked on those few observed cents and was evicted,
    while the identical bucket with *zero* priced records survived on its
    magnitude.  Adding one price must never delete the magnitude that
    price does not cover.  A row therefore keeps a claim on the unpriced
    order for exactly the activity whose dollars are still unknown -- the
    ledger's own ``tokens_with_unknown_cost`` wherever it reports one --
    and only a fully covered row is left to the dollar order alone.
    Either key may be ``None``, but never both: a row no order can see is
    a silent omission.
    """
    observed = _ledger_row_observed_cost(row)
    unpriced: float | None = None
    if isinstance(row, Mapping):
        known = _ledger_row_number(
            row, ("cost_known_records", "cost_observed_tasks")
        )
        unknown = _ledger_row_number(
            row, ("cost_unknown_records", "cost_unobserved_tasks")
        )
        population = _ledger_row_number(row, ("records", "decided_tasks"))
        if population is None and known is not None and unknown is not None:
            population = known + unknown
        if known is not None and population is not None and known < population:
            unpriced = _ledger_row_number(row, ("tokens_with_unknown_cost",))
            if unpriced is None:
                unpriced = _ledger_row_magnitude(row)
    if observed is None and unpriced is None:
        unpriced = _ledger_row_magnitude(row)
    return (observed, unpriced)


def _row_bound(total: int, returned: int, *, ranked_by: str) -> dict[str, Any]:
    """Explicit no-silent-omission receipt for one bounded dimension.

    ``ranked_by`` names the order the bound applied, so a reader of a
    truncated dimension knows which rows survived and why.
    """
    return {
        "total_count": total,
        "returned_count": returned,
        "truncated": returned < total,
        "ranked_by": ranked_by,
    }


def _bounded_cost_rows(
    rows: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Cost-first deterministic top-N slice of one model-keyed dimension.

    Ranking on tokens alone evicted the expensive low-token model and kept
    the cheap high-token one -- an inversion of the question a cost summary
    exists to answer.  Ranking on dollars alone is the mirror failure: an
    unpriced bucket aggregates to ``cost_usd`` 0.0 and would be cut as if
    it were free, which is the one thing
    ``cost_quality.zero_cost_is_free = false`` denies.  Rows therefore
    rank by observed dollars, by still-unpriced activity, or -- where the
    provider priced only part of the bucket -- by both, and the bound is
    filled from the two orders in turn so neither can starve the other.  A
    row present in both takes the first slot either order reaches it in,
    never two.  Each order is total, so one ledger always yields the same
    rows.
    """
    priced: dict[str, float] = {}
    unpriced: dict[str, float] = {}
    for key in rows:
        observed, activity = _ledger_row_cost_rank(rows[key])
        if observed is not None:
            priced[key] = observed
        if activity is not None:
            unpriced[key] = activity
    by_cost = sorted(priced, key=lambda key: (-priced[key], key))
    by_activity = sorted(unpriced, key=lambda key: (-unpriced[key], key))
    ordered: list[str] = []
    seen: set[str] = set()
    for index in range(max(len(by_cost), len(by_activity))):
        for order in (by_cost, by_activity):
            if index >= len(order) or order[index] in seen:
                continue
            seen.add(order[index])
            ordered.append(order[index])
    kept = ordered[:_COST_LEDGER_SUMMARY_TOP_N]
    return (
        {key: rows[key] for key in kept},
        _row_bound(
            len(rows),
            len(kept),
            ranked_by="observed_cost_usd_then_unpriced_activity",
        ),
    )


def _is_iso_day(key: Any) -> bool:
    """True only for a ``YYYY-MM-DD`` bucket: a day's identity is its date."""
    text = str(key)
    return (
        len(text) == 10
        and text[4] == "-"
        and text[7] == "-"
        and text[:4].isdigit()
        and text[5:7].isdigit()
        and text[8:].isdigit()
    )


def _bounded_day_rows(
    rows: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Recent-first bounded slice of ``by_day`` that keeps undated spend.

    ``_aggregate`` files a record with no timestamp under ``unknown``, and
    a plain reverse-lexical order ranks that string above every ISO date:
    the bound spent a slot on a bucket that is not a day at all and evicted
    a real recent one.  Dates rank first and most-recent-first; undated
    buckets are retained beside them instead of competing with them, so
    neither the days nor the undated spend disappears.  Both groups are
    capped, so the dimension stays bounded however history grows.
    """
    dated = sorted((key for key in rows if _is_iso_day(key)), reverse=True)
    undated = sorted(key for key in rows if not _is_iso_day(key))
    kept = (
        dated[:_COST_LEDGER_SUMMARY_TOP_N]
        + undated[:_COST_LEDGER_SUMMARY_TOP_N]
    )
    return (
        {key: rows[key] for key in kept},
        _row_bound(
            len(rows), len(kept), ranked_by="most_recent_day_then_undated"
        ),
    )


def _bounded_outcome_routes(
    routes: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Deterministic top-N model slice of the outcome-route tree.

    Models rank by token magnitude summed across their route tree, key as
    tie-break.  A kept model's subtree stays intact: its breadth is bounded
    by the provider catalog, not by usage history.  Truth outside
    ``routes`` (UNKNOWN/UNMEASURED accounting, claim boundary) is not this
    function's to touch.
    """

    def _model_magnitude(model_routes: Any) -> float:
        total = 0.0
        if isinstance(model_routes, Mapping):
            for families in model_routes.values():
                if not isinstance(families, Mapping):
                    continue
                for risks in families.values():
                    if not isinstance(risks, Mapping):
                        continue
                    for row in risks.values():
                        total += _ledger_row_magnitude(row)
        return total

    ordered = sorted(
        routes, key=lambda model: (-_model_magnitude(routes[model]), model)
    )
    kept = ordered[:_COST_LEDGER_SUMMARY_TOP_N]
    return (
        {model: routes[model] for model in kept},
        _row_bound(
            len(routes),
            len(kept),
            ranked_by="summed_matched_attempt_token_magnitude",
        ),
    )


def _summary_day_row(row: Any) -> Any:
    """Keep only ``_COST_LEDGER_DAY_ROW_FIELDS`` of one ``by_day`` bucket."""
    if not isinstance(row, Mapping):
        return row
    return {
        field: row[field]
        for field in _COST_LEDGER_DAY_ROW_FIELDS
        if field in row
    }


def _fold_route_partitions(families: Any) -> tuple[dict[str, Any], int]:
    """Sum one adapter's family/risk leaves into a row; an incomplete leaf keeps it UNKNOWN."""
    leaves: list[Any] = []
    if isinstance(families, Mapping):
        for risks in families.values():
            leaves.extend(
                risks.values() if isinstance(risks, Mapping) else [risks]
            )
    else:
        leaves.append(families)
    totals = dict.fromkeys(_COST_LEDGER_ROUTE_COUNTERS, 0.0)
    unknown = False
    for leaf in leaves:
        leaf_row = leaf if isinstance(leaf, Mapping) else {}
        if leaf_row.get("state") not in ("MEASURED", "UNMEASURED"):
            unknown = True
        for field in _COST_LEDGER_ROUTE_COUNTERS:
            value = _ledger_row_number(leaf_row, (field,))
            if value is None:
                unknown = True
            else:
                totals[field] += value
    matched = int(totals["matched_decided_tasks"])
    accepted = int(totals["accepted_outcomes"])
    attempts = totals["attempt_records"]
    cost = round(totals["total_cost_usd"], 6)
    if unknown or totals["cost_unknown_attempts"] > 0:
        state = "UNKNOWN"
    elif accepted == 0:
        state = "UNMEASURED"
    else:
        state = "MEASURED"
    row = {
        "matched_decided_tasks": matched,
        "accepted_outcomes": accepted,
        "rejected_outcomes": int(totals["rejected_outcomes"]),
        "total_cost_usd": cost,
        "cost_coverage": (
            round(totals["cost_known_attempts"] / attempts, 6)
            if attempts
            else None
        ),
        "acceptance_rate": round(accepted / matched, 6) if matched else None,
        "cost_per_accepted_outcome_usd": (
            round(cost / accepted, 6) if state == "MEASURED" else None
        ),
        "state": state,
    }
    return row, len(leaves)


def _fold_outcome_routes(
    routes: Mapping[str, Any],
) -> tuple[dict[str, Any], int]:
    """Fold each kept model's adapters to one row; count the leaves folded."""
    folded: dict[str, Any] = {}
    partitions = 0
    for model, adapters in routes.items():
        if not isinstance(adapters, Mapping):
            folded[model] = adapters
            continue
        folded[model] = {}
        for adapter, families in adapters.items():
            row, count = _fold_route_partitions(families)
            folded[model][adapter] = row
            partitions += count
    return folded, partitions


@mcp.tool()
def aiworkhub_task_cost_ledger(
    runner: str | None = None,
    topic: str | None = None,
    status: str | None = None,
    include_tasks: bool = False,
    full: bool = False,
) -> dict[str, Any]:
    """READ-ONLY: bounded cost summary, with opt-in detailed dimensions.

    Default mode retains cost/cache truth plus provider, model and day
    aggregates, and stays bounded as usage history grows.  ``by_model``,
    ``cost_per_accepted_outcome.routes`` and ``model_outcomes.models``
    each return at most ``_COST_LEDGER_SUMMARY_TOP_N`` rows.  ``by_day``
    is bounded as two independent groups -- up to
    ``_COST_LEDGER_SUMMARY_TOP_N`` most-recent dated buckets beside up to
    ``_COST_LEDGER_SUMMARY_TOP_N`` undated ones -- so its exact ceiling is
    ``2 * _COST_LEDGER_SUMMARY_TOP_N`` rows, not ``N``; undated spend is
    retained rather than made to compete with real days for one shared
    bound.  Every bounded dimension carries explicit ``total_count``/
    ``returned_count``/``truncated``/``ranked_by`` metadata under
    ``summary_row_bounds``, so no row is dropped silently.  The two
    model-keyed dimensions rank by observed dollars rather than tokens; a
    bucket whose provider reported no price ranks on its activity instead
    of being cut as though it were free, and a partially priced bucket
    ranks in both orders so one cheap priced record cannot hide the
    magnitude whose dollars are still unknown.  Per-runner and per-topic
    maps are available with ``full=true``; task rows remain independently
    opt-in through ``include_tasks``.

    Kept rows are also narrower than ``full=true``.  Each kept model's
    ``cost_per_accepted_outcome.routes`` adapter folds its family/risk
    partitions into one total row, re-derived from summed counters so an
    UNKNOWN partition keeps it UNKNOWN; the fold is receipted under
    ``summary_row_bounds``.  ``by_day`` rows keep ``records``,
    ``total_tokens``, ``cost_usd``, ``cost_unknown_records`` and
    ``cache_hit_ratio``.  ``full=true`` returns both exactly as built.

    The repository binding is what makes those aggregates answerable.
    ``build_cost_ledger`` reads canonical usage events only when it is given a
    root; without one it parses the human-readable usage report, whose lines
    carry no model, provider or timestamp, so every dimension this docstring
    promises collapsed to ``unknown``.  Measured 2026-09-02 on this repository:
    unbound 590 rows / 1 model / 1 provider / 1 day / 0 usage-observed / 0
    cache-observed / 0 routes; bound 3,509 rows / 28 models / 8 providers / 36
    days / 2,267 usage-observed / 1,869 cache-observed / 13 routes.  Every
    other caller (dashboard, manager tools, evidence instruments) already
    passed a root; this tool -- the manager's own cost surface -- did not, so
    routing by cost and difficulty had no measurement to steer by
    (NF-2026-00542).

    Args:
        runner: Only count usage by this runner; omit for all runners.
        topic: Only count usage for this topic; omit for all topics.
        status: Only count usage recorded with this task status; omit for all statuses.
        include_tasks: Include one row per task as well as the aggregates; default false.
        full: Return the full snapshot exactly as built, including the per-runner and per-topic maps, instead of the bounded summary; default false.
    """

    result = cost_ledger.build_cost_ledger(
        repo_root=core.repo_root(),
        runner=runner,
        topic=topic,
        status=status,
        include_tasks=include_tasks,
    )
    if full:
        return {
            **result,
            "snapshot_mode": "full",
            "full_snapshot_available": True,
        }

    aggregates = result.get("aggregates")
    aggregate_map = dict(aggregates) if isinstance(aggregates, Mapping) else {}
    summary_dimensions = ("by_model", "by_provider", "by_day")
    by_model, model_bound = _bounded_cost_rows(
        aggregate_map.get("by_model", {})
    )
    by_day, day_bound = _bounded_day_rows(aggregate_map.get("by_day", {}))
    result["aggregates"] = {
        "by_model": by_model,
        "by_provider": aggregate_map.get("by_provider", {}),
        "by_day": {day: _summary_day_row(row) for day, row in by_day.items()},
    }
    row_bounds = {"by_model": model_bound, "by_day": day_bound}
    outcome = result.get("cost_per_accepted_outcome")
    routes_map = outcome.get("routes") if isinstance(outcome, Mapping) else None
    if isinstance(routes_map, Mapping):
        bounded_routes, routes_bound = _bounded_outcome_routes(routes_map)
        folded_routes, folded_partitions = _fold_outcome_routes(bounded_routes)
        bounded_outcome = dict(outcome)
        bounded_outcome["routes"] = folded_routes
        result["cost_per_accepted_outcome"] = bounded_outcome
        row_bounds["cost_per_accepted_outcome_routes"] = {
            **routes_bound,
            "folded": {
                "levels": ["family", "risk"],
                "partitions": folded_partitions,
            },
        }
    # build_cost_ledger also emits one row per model it ever saw under
    # model_outcomes.models.  That dimension grows with usage history
    # exactly like by_model, and passing it through untouched kept the
    # default summary growing after by_model had stopped.  Only the row map
    # is bounded: schema_id, association_only, attribution and
    # unmatched_decisions are totals about the whole population, so they
    # stay whole.
    outcomes = result.get("model_outcomes")
    outcome_models = (
        outcomes.get("models") if isinstance(outcomes, Mapping) else None
    )
    if isinstance(outcome_models, Mapping):
        bounded_models, models_bound = _bounded_cost_rows(outcome_models)
        bounded_outcomes = dict(outcomes)
        bounded_outcomes["models"] = bounded_models
        result["model_outcomes"] = bounded_outcomes
        row_bounds["model_outcomes_models"] = models_bound
    result.update({
        "snapshot_mode": "summary",
        "full_snapshot_available": True,
        # Derive the omission receipt from the real aggregate map instead of a
        # hand-maintained literal.  build_cost_ledger produces six dimensions
        # (by_topic/by_runner/by_model/by_provider/by_role/by_day); the summary
        # keeps three.  A hardcoded list named only by_topic/by_runner and so
        # dropped by_role -- worker vs reviewer spend -- with no trace.
        "omitted_dimensions": sorted(
            key for key in aggregate_map if key not in summary_dimensions
        ),
        # Bounded rows are counted, never silently dropped: each bounded
        # dimension names its total, returned and truncated truth.
        "summary_row_bounds": row_bounds,
        "detail_request": {"full": True},
    })
    return result


# ---------------------------------------------------------------------------
# B275: read-only completion-inbox view combining review_queue, stale
# processing, runner-mismatch warnings, and latest validation facts into one
# tool for Codex orchestration. completion_inbox.py shells out only to the
# pre-existing read-only `core.list_tasks`/`core.show_task` (never a write
# command) -- see completion_inbox.py's module docstring for the full
# read-path/invariant note. Additive wiring only; no existing tool touched.
# ---------------------------------------------------------------------------


def _enrich_operational_failures_from_processes(
    operational_failures: Any, compact_processes: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Return enriched copies of ``operational_failures`` from process rows.

    Index ``compact_processes`` by exact non-empty ``request_id`` and, when a
    failure row carries that exact ``request_id``, copy the process ``error``
    when the failure has no ``operational_error`` and copy
    ``workspace_retained`` whenever the process row exposes it (including
    ``False``). Duplicate exact request rows resolve latest-wins by the last
    ``compact_processes`` occurrence. Resolution uses only the failure's
    ``request_id`` field -- never ``task_id`` and never ``launch_request_id``.
    """
    if not isinstance(operational_failures, list) or not operational_failures:
        return operational_failures
    latest_by_request: dict[str, dict[str, Any]] = {}
    for row in compact_processes:
        if not isinstance(row, Mapping):
            continue
        request_id = row.get("request_id")
        if isinstance(request_id, str) and request_id:
            latest_by_request[request_id] = row
    enriched: list[dict[str, Any]] = []
    for failure in operational_failures:
        if not isinstance(failure, Mapping):
            enriched.append(failure)
            continue
        failure_dict: dict[str, Any] = dict(failure)
        request_id = failure.get("request_id")
        match = (
            latest_by_request.get(request_id)
            if isinstance(request_id, str) and request_id
            else None
        )
        if match is None:
            enriched.append(failure_dict)
            continue
        enriched_failure = failure_dict
        if not enriched_failure.get("operational_error") and match.get("error"):
            enriched_failure["operational_error"] = match["error"]
        if "workspace_retained" in match:
            enriched_failure["workspace_retained"] = match["workspace_retained"]
        enriched.append(enriched_failure)
    return enriched


@mcp.tool()
def aiworkhub_completion_inbox(
    topic: str | None = None,
    limit: int = 200,
    stale_processing_hours: float = completion_inbox.DEFAULT_STALE_PROCESSING_HOURS,
) -> dict[str, Any]:
    """READ-ONLY: combined completion-inbox facts for Codex orchestration.

    Use this for the review queue together with failures and stale work; use
    aiworkhub_review_packet for one candidate's full review evidence.

    Returns five facets in one call: ``review_queue`` (tasks awaiting Codex
    review; this tool owns the review-queue question, NF-2026-00977),
    ``operational_failures`` (legacy finalizer failures eligible for
    retained retry), ``stale_processing`` (claimed tasks with no recent
    artifact/validation activity, default threshold 24h), ``runner_mismatch_warnings``
    (batch-token mismatches between a runner name and the task_id it
    claimed -- a local pure replica of
    ``AITools/taskctl.py::_runner_task_batch_mismatch``), and
    ``latest_validation_facts`` (the most recently recorded validation_status/
    validation_error/blocker_reason per task). The MCP reply is then folded: live processes only, no blocked facts.

    FROZEN READ-ONLY CONTRACT -- no write-gate toggle, no mutation
    parameters. Only issues `taskctl list`/`taskctl show` (both read-only).
    Never calls taskctl done/review/start/auto-pickup/add-card/export-jsonl.
    Never mutates queue or audit state. Never launches agents or processes
    beyond the existing `taskctl.py` read-only child-process calls.

    Args:
        topic: Only include tasks with this topic; omit to include every topic.
        limit: Maximum cards read per queue status (pending, processing, review, blocked); default 200, clamped to 1-500.
        stale_processing_hours: Hours without recorded activity after which a processing task is listed under stale_processing, oldest first; default 24.
    """

    result = completion_inbox.build_completion_inbox(
        topic=topic,
        limit=limit,
        stale_processing_hours=stale_processing_hours,
    )
    # Additive process evidence: taskctl remains lifecycle authority, while
    # launcher exits/timeouts are visible in the same polling call Codex uses
    # for review-ready work.
    process_report = process_launcher.default_manager().list_processes(limit=limit)
    compact_processes: list[dict[str, Any]] = []
    for row in process_report.get("processes", []):
        if not isinstance(row, Mapping):
            continue
        compact: dict[str, Any] = {}
        for key in (
            "request_id",
            "task_id",
            "runner",
            "topic",
            "adapter_id",
            "model",
            "state",
            "exit_code",
            "timestamp",
            "finished_at",
            "accepted",
            "review_ready",
            "liveness_lost",
            "workspace_retained",
        ):
            if key in row:
                compact[key] = row[key]
        if row.get("error"):
            compact["error"] = str(row["error"])[:500]
        usage = row.get("usage")
        if isinstance(usage, Mapping):
            compact["usage"] = {
                key: usage[key]
                for key in (
                    "usage_observed",
                    "input_tokens",
                    "output_tokens",
                    "visible_output_tokens",
                    "reasoning_output_tokens",
                    "cached_input_tokens",
                    "cache_creation_input_tokens",
                    "cache_write_input_tokens",
                    "observed_model",
                    "model_observed",
                    "cost_observed",
                    "cost_usd",
                )
                if key in usage
            }
        token_budget = row.get("token_budget")
        if isinstance(token_budget, Mapping):
            compact["token_budget"] = {
                key: token_budget[key]
                for key in (
                    "cap_tokens",
                    "accepted_total_tokens",
                    "cap_enforceable",
                    "telemetry_authority",
                )
                if key in token_budget
            }
        compact_processes.append(compact)
    result["agent_processes"] = {
        key: value
        for key, value in process_report.items()
        if key != "processes"
    }
    result["agent_processes"].update({
        "schema_id": "aiworkhub.completion_process_summary.v1",
        "processes": compact_processes,
        "detail_fields_omitted": True,
        "detail_tool": "aiworkhub_agent_task_status",
    })
    # Additive read-only adapter readiness (installed / credential_present /
    # endpoint / supported_models / launchable / exact blocker_reason) so Codex
    # sees whether a deepseek_copilot_cli launch is possible BEFORE claiming a
    # task. Exposed here (not as a new tool) to preserve the frozen v1 tool
    # contract; it never exposes the DeepSeek key contents or any hash of them.
    repo_root = core.repo_root()
    readiness = deepseek_credentials.adapter_readiness(repo=repo_root)
    # ``adapter_readiness`` preserves credential/endpoint compatibility fields,
    # but executable presence alone is not route launchability (notably for
    # native CLI adapters on Windows without AppContainer). Overlay the exact
    # canonical preflight verdict so this inbox cannot contradict Preflight.
    preflight = repo_policy.build_preflight(repo_root)
    route_truth = {
        str(item.get("adapter_id") or ""): item
        for item in preflight.get("providers", [])
        if isinstance(item, Mapping)
    }
    for adapter in readiness.get("adapters", []):
        if not isinstance(adapter, dict):
            continue
        route = route_truth.get(str(adapter.get("adapter_id") or ""))
        if route is None:
            continue
        adapter["launchable"] = bool(route.get("launchable"))
        adapter["status"] = str(route.get("status") or "unavailable")
        adapter["sandbox_backend"] = str(route.get("sandbox_backend") or "")
        adapter["blocker_reason"] = (
            ""
            if route.get("launchable")
            else str(route.get("reason") or adapter.get("blocker_reason") or "not_launchable")
        )[:300]
        adapter["launchability_authority"] = repo_policy.PREFLIGHT_SCHEMA_ID
    readiness["preflight_schema_id"] = preflight.get("schema_id")
    result["adapter_readiness"] = readiness
    result["operational_failures"] = _enrich_operational_failures_from_processes(
        result.get("operational_failures"), compact_processes
    )
    return completion_inbox.fold_completion_inbox_reply(result)


REVIEW_PACKET_BATCH_MAX = 8


def _validation_failed_review_state(card: Any) -> dict[str, Any]:
    """NF-2026-02802: ``reviewable_validation_failed`` + its named refusal, or ``{}``."""
    from . import review_orchestrator  # local: keeps the import graph acyclic

    return review_orchestrator.validation_failed_review_fields(card)


def _review_packet_one(request_id: str, task_id: str, max_bytes: int) -> dict[str, Any]:
    """One request's review packet: the body of a single ``aiworkhub_review_packet`` call."""
    manager = process_launcher.default_manager()
    resolved_task_id = str(task_id or "")
    task_id_source = "caller" if resolved_task_id else ""
    status_card: Any = None
    if not resolved_task_id:
        # The packet is request-scoped; resolving the task id from the same
        # read-only status path ``aiworkhub_agent_task_status`` uses keeps the
        # caller from having to hold both ids to ask one question.
        status = manager.status(request_id)
        if isinstance(status, dict):
            card = status.get("task_card")
            status_card = card
            resolved_task_id = str(
                status.get("task_id")
                or (card.get("task_id") if isinstance(card, dict) else "")
                or ""
            )
        if resolved_task_id:
            task_id_source = "request_status"
    preview = manager.accept_preview(request_id, resolved_task_id)
    # The review-ready verdict was recorded before the reviewers ran, so the
    # reviewers' sealed reports are read live for the selected reviewers.
    reviewer_ids = preview.get("reviewer_request_ids") if isinstance(preview, dict) else None
    reports = (
        process_launcher_accept_review.preview_reviewer_reports(
            manager, resolved_task_id, request_id, reviewer_ids
        )
        if isinstance(reviewer_ids, list) and reviewer_ids
        else []
    )
    packet = completion_inbox.review_packet(
        request_id,
        task_id=resolved_task_id,
        accept_preview=preview if isinstance(preview, dict) else None,
        max_bytes=max_bytes,
        **({"reviewer_reports": reports} if reports else {}),
    )
    if isinstance(packet, dict):
        packet["task_id_source"] = task_id_source or "unresolved"
        if isinstance(reviewer_ids, list) and reviewer_ids and not reports:
            # Selected reviewers, but no sealed report was read: the lens
            # counts fall back to the pre-review verdict and are not live.
            packet["reviewer_reports_unavailable"] = True
        # NF-2026-02240: the host validation stage is its own section, only for an
        # opted-in card whose stage ran. NF-2026-02492: the card is the stored one
        # joined with its review_ready evidence's env-skip routes, as accept sees it.
        stored_card = host_validation_stage.review_packet_card(
            core.repo_root(), resolved_task_id, request_id
        )
        host_section = host_validation_stage.review_packet_section(
            core.repo_root(), request_id, stored_card
        )
        if host_section is not None:
            packet["host_validation"] = host_section
        # NF-2026-02802: a validation_failed candidate's auto-review verdict, from
        # the ONE predicate; absent for any other card. The card is the stored one
        # read above (a caller-supplied task_id never costs a status call); the
        # task-id-less path reuses the status reply it already fetched.
        packet.update(_validation_failed_review_state(
            status_card if status_card is not None else stored_card
        ))
    return packet


def _review_packet_member(request_id: str, max_bytes: int) -> dict[str, Any]:
    """One batch member; a failure is that member's named error, never the batch's."""
    try:
        packet = _review_packet_one(request_id, "", max_bytes)
    except Exception as exc:  # noqa: BLE001 -- reported per member, by type
        return {
            "schema_id": completion_inbox.REVIEW_PACKET_SCHEMA_ID,
            "request_id": request_id,
            "ok": False,
            "readonly": True,
            "error": "review_packet_member_failed",
            "exception_type": type(exc).__name__,
        }
    if not isinstance(packet, dict):
        return {
            "schema_id": completion_inbox.REVIEW_PACKET_SCHEMA_ID,
            "request_id": request_id,
            "ok": False,
            "readonly": True,
            "error": "review_packet_member_not_a_packet",
        }
    return packet


def _review_packet_batch(request_ids: list[Any], max_bytes: int) -> dict[str, Any]:
    ids = [str(value or "") for value in request_ids]
    base: dict[str, Any] = {
        "schema_id": "aiworkhub.review_packet_batch.v1",
        "readonly": True,
        "request_count": len(ids),
        "request_ids_limit": REVIEW_PACKET_BATCH_MAX,
    }
    if not ids:
        return {**base, "ok": False, "error": "request_ids_empty"}
    if len(ids) > REVIEW_PACKET_BATCH_MAX:
        return {**base, "ok": False, "error": "request_ids_limit_exceeded"}
    blank = [index for index, value in enumerate(ids) if not value]
    if blank:
        return {**base, "ok": False, "error": "request_ids_blank_member",
                "blank_indexes": blank}
    per_packet_max_bytes = int(max_bytes) // len(ids)
    # Independent read-only reads; map() keeps the caller's order.
    workers = max(1, min(len(ids), os.cpu_count() or 1))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        packets = list(
            executor.map(
                lambda rid: _review_packet_member(rid, per_packet_max_bytes), ids
            )
        )
    return {
        **base,
        "ok": True,
        "per_packet_max_bytes": per_packet_max_bytes,
        "member_error_count": sum(1 for packet in packets if packet.get("ok") is not True),
        "packets": packets,
    }


# NF-2026-00977: review_packet owns the review question; view=checklist is the
# queue-wide checklist the folded aiworkhub_task_review_summarize alias returns.
_REVIEW_VIEWS = ("packet", "checklist")
ReviewView = Literal["packet", "checklist"]


@mcp.tool()
def aiworkhub_review_packet(
    request_id: str = "",
    task_id: str = "",
    max_bytes: int = 90_000,
    request_ids: list[str] | None = None,
    view: ReviewView = "packet",
    task_ids: list[str] | None = None,
    batch_label: str | None = None,
    detail: ReplyDetail = "summary",
) -> dict[str, Any]:
    """READ-ONLY: ONE bounded review packet for a ``review_ready`` candidate.

    Every fact a manager needs to decide a candidate is already persisted --
    validation rows with their declared commands and output tails, the quality
    gate's checks and blockers, the worker MCP gate and its receipt-conformance
    verdict, required outputs, destructive-diff checks, the effective tier and
    its per-lens status, the deduped reviewer findings, the reachability
    observation -- spread across six nested objects on one card. This returns
    them together, under a measured byte bound.

    Measured over all 419 real cards carrying a quality gate: min 1,662 B, p50
    6,387 B, p90 8,813 B, max 13,799 B, 0 needing truncation. It replaces per
    candidate 10 task-scoped calls at p50 (p90 21) and, session-wide, 1,688
    hand-written Bash re-derivations (pytest 611, attempt-artifact reads 242,
    task_queue.sqlite scripts 250, log tails 113, git diff 155) totalling
    1.45 MB.

    Nothing here is a verdict: every status was decided by the gate that
    recorded it, and accepting still runs the whole fold in
    ``aiworkhub_agent_accept_review``. The one live computation is
    ``aiworkhub_agent_accept_preview`` -- itself read-only -- which
    ``aiworkhub_completion_inbox`` cannot call because it holds no launch
    authority, so it is computed here and passed in.

    The ``decision`` section prefills the argument dicts for
    aiworkhub_agent_accept_review, one aiworkhub_manager_review_finding_dispose
    per undisposed finding, and aiworkhub_task_reject_review; it
    never picks a disposition or a verdict and is never dropped before an
    evidence section.

    ``view="checklist"`` (NF-2026-00977) answers the queue-wide review
    question instead: the review queue grouped by topic/runner with validation
    commands, allowed_writes counts and a Codex-ready review checklist, optionally
    narrowed by task_ids. It takes task_ids/batch_label, never a request id.

    Args:
        request_id: Id of the review_ready worker request to build the packet for; leave empty when request_ids is given, or pass task_id alone to use that card's current review request (the reply's request_id_source says which).
        task_id: Id of the task card that request belongs to; omit to resolve it from the request's status (the reply's task_id_source says which). Not accepted with request_ids.
        max_bytes: Byte bound for the packet, default 90000; lowest-priority sections are dropped until it fits and listed under truncation.dropped_sections. With request_ids it is split evenly across the packets.
        request_ids: Up to 8 review_ready request ids to read in one call instead of request_id; returns {packets, per_packet_max_bytes}, each packet built exactly like a single call with the split budget, and a member that fails carries its own error without failing the batch.
        view: packet (default) for one candidate's bounded review packet, or checklist for the whole review queue grouped by topic/runner with its review checklist; any other value is refused.
        task_ids: checklist view only: keep only these task ids in codex_review_checklist; omit to keep every task waiting in the review queue.
        batch_label: checklist view only: free-text label echoed back as batch_label in the reply; it does not filter anything.
        detail: summary (default) folds only green or advisory evidence of an ok packet (passed validation output tails, passed gate checks, non-blocking out-of-scope citation drift, finding_diff_context, a non-red base_ci, fully acked steering), each listed under folded_sections as {bytes, sha256}; full returns today's whole packet. Applies to each request_ids member alike; errors and the checklist view are unchanged; any other value is refused.
    """

    detail_refusal = _detail_refusal(detail, _REPLY_DETAIL_MODES)
    if detail_refusal is not None:
        return {"schema_id": completion_inbox.REVIEW_PACKET_SCHEMA_ID, "readonly": True,
                **detail_refusal}
    if view not in _REVIEW_VIEWS:
        return {
            "schema_id": completion_inbox.REVIEW_PACKET_SCHEMA_ID,
            "ok": False,
            "readonly": True,
            "error": "unknown_view",
            "view": str(view)[:32],
            "accepted": list(_REVIEW_VIEWS),
        }
    if view == "checklist":
        if request_id or task_id or request_ids:
            return {
                "schema_id": completion_inbox.REVIEW_PACKET_SCHEMA_ID,
                "ok": False,
                "readonly": True,
                "error": "checklist_view_takes_task_ids_not_request_ids",
            }
        return _review_checklist_reply(task_ids, batch_label)
    if task_ids or batch_label:
        return {
            "schema_id": completion_inbox.REVIEW_PACKET_SCHEMA_ID,
            "ok": False,
            "readonly": True,
            "error": "task_ids_and_batch_label_need_view_checklist",
        }
    # NF-2026-02426: MCP clients send [] for an omitted optional array; treat it as absent.
    if request_ids == [] and (request_id or task_id):
        request_ids = None
    if request_ids is not None:
        if request_id or task_id:
            return {
                "schema_id": "aiworkhub.review_packet_batch.v1",
                "ok": False,
                "readonly": True,
                "error": "request_ids_exclusive_with_request_id_and_task_id",
            }
        return _review_batch_at_detail(_review_packet_batch(list(request_ids), max_bytes), detail)
    if not request_id and not task_id:
        return {
            "schema_id": completion_inbox.REVIEW_PACKET_SCHEMA_ID,
            "ok": False,
            "readonly": True,
            "error": "request_id_or_request_ids_required",
        }
    resolved, source, refusal = _request_id_for_tool(
        request_id, task_id, prefer="review", tool="aiworkhub_review_packet"
    )
    if refusal is not None:
        return {"schema_id": completion_inbox.REVIEW_PACKET_SCHEMA_ID, "readonly": True, **refusal}
    return _reply_at_detail(
        _with_request_id_source(
            _review_packet_one(resolved, task_id, max_bytes), resolved, source
        ),
        detail,
        manager_reply_compact.compact_review_packet,
    )


_VALIDATION_REPLAY_AUTO_RECOVERY_REASONS = frozenset(
    {
        "validation_only_replay_claim_binding_invalid",
        "validation_only_replay_claim_epoch_mismatch",
        "validation_only_replay_predecessor_mismatch",
    }
)


@mcp.tool()
def aiworkhub_agent_launch_task(
    task_id: str,
    runner: str | None = None,
    topic: str | None = None,
    adapter_id: str | None = None,
    model: str | None = None,
    owner_prompt: str = "",
    timeout_seconds: int = 7200,
    parallel_overlap: bool = False,
) -> dict[str, Any]:
    """DUAL-GATED: launch one exact local Claude/Codex worker process.

    Requires both AIWORKHUB_ALLOW_LAUNCH=1 and
    AIWORKHUB_ALLOW_WRITES=1. The task card, runner, topic, pending state,
    allowed-write scope, collision guard, adapter, and process limit are all
    validated before a shell-free child process can start.
    ``timeout_seconds`` is retained only as non-enforcing compatibility
    metadata; this API never installs a provider wall-clock deadline.

    ``runner``, ``topic`` and ``adapter_id`` are optional because the server
    already owns them: the card carries runner and topic (the launcher refused
    any value that differed, so typing them asserted rather than decided), and
    the adapter is a pure function of the runner narrowed to the first
    pinnable, policy-allowed entry in canonical tuple order. Omit them and the
    reply's ``launch_identity_derivation`` records exactly what was derived;
    pass them and the explicit value wins and is validated as before. The
    manager identity ``codex`` is never a worker runner.

    Args:
        task_id: Id of the pending task card to launch a worker for.
        runner: Runner that works the card; omit to use the card's runner (a differing value is refused). The manager identity codex is never a worker runner.
        topic: Topic of the card; omit to use the card's topic (a differing value is refused).
        adapter_id: Adapter that runs the worker; omit to derive it from the runner (first pinnable, policy-allowed adapter). An explicit value wins and is validated.
        model: Optional model override for the worker; omit to use the adapter default.
        owner_prompt: Optional extra instructions from the launching owner for the worker; default empty.
        timeout_seconds: Compatibility metadata only, default 7200; no provider wall-clock deadline is enforced and the value is echoed in the reply.
        parallel_overlap: Default false: a card whose source allowed_writes overlap a processing or review card gets them added to depends_on, starts no worker, is refused as serialized_behind and is autolaunched once they are accepted. True launches in parallel anyway with merge_risks reported. Test-only or doc-only overlap never serializes.
    """

    from . import server_ext3

    # NF-2026-00851: a malformed or card-differing runner/topic is refused before a
    # request id is reserved, so no launch blocker is ever recorded under it.
    refusal = server_ext3.launch_identity_refusal(task_id, runner, topic)
    if refusal is not None:
        return refusal

    # NF-2026-02711: the request id is reserved and returned before provisioning;
    # the launch runs in its own thread, in parallel with other cards' launches
    # (NF-2026-02861: _TASK_LAUNCH_LOCK covers only its admission decision).
    def launch(request_id: str) -> dict[str, Any]:
        return _launch_task_once(
            task_id=task_id,
            runner=runner,
            topic=topic,
            adapter_id=adapter_id,
            model=model,
            owner_prompt=owner_prompt,
            timeout_seconds=timeout_seconds,
            request_id=request_id,
            parallel_overlap=parallel_overlap,
        )

    return _bounded_launch(
        task_id, launch, runner=runner, topic=topic, adapter_id=adapter_id,
        # NF-2026-02916: the same launch, resumable by the detached owner.
        spec={"kind": "launch_task", "kwargs": {
            "runner": runner, "topic": topic, "adapter_id": adapter_id, "model": model,
            "owner_prompt": owner_prompt, "timeout_seconds": timeout_seconds,
            **({"parallel_overlap": True} if parallel_overlap else {}),  # NF-2026-03019
        }},
    )


def _launch_task_internal(
    *,
    task_id: str,
    runner: str | None = None,
    topic: str | None = None,
    adapter_id: str | None = None,
    model: str | None = None,
    owner_prompt: str = "",
    timeout_seconds: int = 7200,
    request_id: str | None = None,
    parallel_overlap: bool = False,
) -> dict[str, Any]:
    """Launch body shared by aiworkhub_agent_launch_task and a relaunching reject.

    ``request_id`` is the id ``_bounded_launch`` reserved (NF-2026-02711); it is
    passed to ``manager.launch`` only when given.
    """

    from . import server_ext3

    # NF-2026-00851: the same typed refusal as the tool, before any manager work.
    refusal = server_ext3.launch_identity_refusal(task_id, runner, topic)
    if refusal is not None:
        return refusal
    core.scrub_coordinator_capability_from_environment()
    manager = process_launcher.default_manager()
    launch_kwargs = {
        "task_id": task_id,
        "runner": runner,
        "topic": topic,
        "adapter_id": adapter_id,
        "model": model,
        "owner_prompt": owner_prompt,
        "timeout_seconds": timeout_seconds,
        **({"parallel_overlap": True} if parallel_overlap else {}),  # NF-2026-03019
        **({"request_id": request_id} if request_id is not None else {}),
    }
    result = manager.launch(
        **launch_kwargs,
    )
    blocked_reason = (
        str(result.get("blocked_reason") or result.get("stderr") or "")
        if isinstance(result, dict)
        else ""
    )
    # The launcher stores the claim refusal as ``claim_start_failed:<reason>``
    # (process_launcher_launch_isolated); the recovery set holds bare reasons.
    blocked_reason = blocked_reason.removeprefix("claim_start_failed:")
    if blocked_reason in _VALIDATION_REPLAY_AUTO_RECOVERY_REASONS:
        recovery = core.recover_blocked_rework(
            task_id,
            feedback_reason=(
                "Automatic one-shot rebind after authenticated validation-only "
                f"replay launch blocker: {blocked_reason}"
            ),
            validation_only_replay=True,
        )
        if recovery.get("ok") is True:
            # NF-2026-02711: the retry mints its own id (the first attempt may
            # have bound a claim episode to the reserved one), which the
            # reserved id then names as its successor.
            launch_kwargs.pop("request_id", None)
            result = manager.launch(**launch_kwargs)
            if request_id is not None and isinstance(result, dict):
                from . import launch_request_reservation

                launch_request_reservation.record_successor(
                    manager, request_id, str(result.get("request_id") or "")
                )
        if isinstance(result, dict):
            result["automatic_validation_replay_recovery"] = {
                "attempted": True,
                "succeeded": recovery.get("ok") is True,
                "reason": blocked_reason,
            }
    if isinstance(result, dict):
        result["timeout_seconds"] = timeout_seconds
        result["timeout_enforced"] = False
        result.update(process_launcher_evidence.stall_policy_fields())  # NF-2026-02373
        # NF-2026-02367: a capacity deferral is queued, not failed.
        if result.get("state") == "admission_queued":
            from . import launch_admission

            result = launch_admission.normalize_queued_reply(manager.repo, result)
    return _with_runtime_generation(result)


@mcp.tool()
@_serialize_task_lifecycle_write
def aiworkhub_quality_reviewer_launch(
    target_request_id: str,
    target_task_id: str,
    reviewer_task_id: str,
    runner: str,
    adapter_id: str,
    lens: Literal["correctness", "security", "code_quality"],
    model: str | None = None,
    timeout_seconds: int = 1800,
) -> dict[str, Any]:
    """DUAL-GATED: launch one independent anti-anchored quality reviewer.

    ``timeout_seconds`` is retained only as non-enforcing compatibility
    metadata; this API never installs a reviewer wall-clock deadline.

    Args:
        target_request_id: Id of the worker request whose candidate is reviewed.
        target_task_id: Id of the task card that target request belongs to.
        reviewer_task_id: Id of the reviewer task card that carries this review.
        runner: Runner name that executes the reviewer.
        adapter_id: Adapter that launches the reviewer process, e.g. claude_cli.
        lens: Review lens: correctness, security or code_quality; only one live reviewer per target request and lens is allowed.
        model: Optional model override for the reviewer; omit to use the adapter default.
        timeout_seconds: Compatibility metadata only, default 1800; no wall-clock deadline is enforced and the value is echoed in the reply.
    """

    result = process_launcher.default_manager().launch_quality_reviewer(
        target_request_id=target_request_id,
        target_task_id=target_task_id,
        reviewer_task_id=reviewer_task_id,
        runner=runner,
        adapter_id=adapter_id,
        lens=lens,
        model=model,
        timeout_seconds=timeout_seconds,
        # One live reviewer per target+lens, decided by the launcher under its
        # cross-process registry lock; the refusal is returned unchanged.
        refuse_live_lens=True,
    )
    if isinstance(result, dict) and (
        result.get("error") != "quality_review_lens_already_running"
    ):
        result["timeout_seconds"] = timeout_seconds
        result["timeout_enforced"] = False
        result.update(process_launcher_evidence.stall_policy_fields())  # NF-2026-02373
    return result


@mcp.tool()
def aiworkhub_agent_task_status(
    request_id: str = "", detail: CardDetail = "brief", task_id: str = "", cursor: str = ""
) -> dict[str, Any]:
    """READ-ONLY: inspect one launched process and its authoritative task card.

    Use this for one launched request and its card; use
    aiworkhub_agent_list_processes to find recent requests or
    aiworkhub_task_show for a card by task_id alone.

    ``detail="brief"`` (default) keeps only the lifecycle facts a manager reads
    to learn state: the identity and lifecycle fields, the card's scalar
    lifecycle fields and the latest event's state, exit code, timestamps and
    usage totals. Measured over 21 days the former summary default averaged
    12,765 B/call (792 calls); review decisions come from aiworkhub_review_packet.
    ``detail="summary"`` folds the card's baseline hash maps and
    evidence blobs, its ``terminal_failure``/``rework_predecessor``/
    ``template_provenance.expanded_contract``, and its static contract text
    (objective/acceptance/validation/read_first/template_provenance/
    project_context/forbidden/required_outputs/mandatory_changed_outputs) to
    {summarized, bytes, sha256} -- identity and lifecycle fields (task_id,
    title, status, substatus, runner, topic, request ids, allowed_writes
    count) stay exact. The latest event's validation/quality_gate/
    worker_mcp_gate/token_budget/project_context fold the same way, without
    redundant field-name inventories. Repeated retry/reroute reasons and the
    minimality contract fold to identity; named artifact/delivery/review receipts
    retain status, errors and explicit observed/unknown flags alongside identity.
    Failure/liveness fields and usage metrics stay exact.
    The manager-authored bodies (``review_feedback``, ``recovery_feedback``,
    ``history``) fold the same way, and the reply carries
    ``card_sha256``/``card_bytes`` plus ``review_findings_count`` when the card
    records reviewer reports: measured avg 11 KB/call over 48 calls, max 33 KB
    (NF-2026-01447).
    ``"evidence"`` keeps all of the above exact (baselines still folded);
    ``"full"`` returns the raw status payload.
    ``"evidence"`` is bounded (NF-2026-02256): when the compact JSON of the
    ``task_card`` and ``latest_event`` sections exceeds
    ``evidence_paging.EVIDENCE_PAGE_CAP_BYTES`` (64 KB) the reply carries the
    leading section keys that fit plus ``evidence_truncated``,
    ``evidence_total_bytes``, ``evidence_sha256`` and ``continuation_cursor``;
    pass that cursor back to read the next page. A cursor for a card that
    changed since refuses with ``evidence_cursor_stale``.

    Args:
        request_id: Id of the launched worker request to inspect; omit and pass task_id to inspect that card's latest launched request (the reply's request_id_source says which).
        detail: brief (default) keeps the lifecycle facts only; summary folds bulky card and event bodies to size and sha256 digests while identity and lifecycle fields stay exact; evidence keeps the evidence exact too, paged at 64 KB; full returns the raw status payload.
        task_id: Id of the task card whose latest launched request to inspect, used only when request_id is omitted; default empty.
        cursor: continuation_cursor from a previous detail=evidence reply, to read the next evidence page; default empty (first page).
    """

    refusal = _detail_refusal(detail, _CARD_DETAIL_MODES)
    if refusal is not None:
        return refusal
    if cursor and detail != "evidence":
        return evidence_paging.cursor_detail_refusal(detail)
    resolved, source, refusal = _request_id_for_tool(
        request_id, task_id, prefer="launch", tool="aiworkhub_agent_task_status"
    )
    if refusal is not None:
        return refusal
    request_id = resolved
    result = process_launcher.default_manager().status(request_id)
    if detail == "full" or not isinstance(result, dict) or not result.get("ok"):
        if isinstance(result, dict) and result.get("ok"):
            result = {**result, **_validation_failed_review_state(result.get("task_card"))}
        return _with_accept_job(
            _with_request_id_source(result, request_id, source), request_id, task_id, result
        )
    folded = dict(result)
    summarized = detail in ("summary", "brief")
    if summarized:
        first_failure = mcp_summary_folds.first_failure_from_status(
            result.get("latest_event"), result.get("task_card")
        )
        if first_failure is not None:
            folded["first_failure"] = first_failure
    card = folded.get("task_card")
    identity: dict[str, Any] | None = None
    findings: int | None = None
    if isinstance(card, dict):
        identity = _card_identity(card)
        findings = _review_findings_count(card)
        card = core.summarize_card_baselines(card)
        if summarized:
            card = core.summarize_evidence(card)
            card = mcp_summary_folds.fold_task_card_for_process_status(card)
            card = _fold_card_manager_bodies(card)
        elif detail == "evidence":
            card = mcp_summary_folds.dedupe_repeated_subtrees(card)
        folded["task_card"] = card
    latest = folded.get("latest_event")
    if isinstance(latest, dict):
        latest = core.summarize_card_baselines(latest)
        if summarized:
            latest = core.summarize_evidence(latest, paths=core.EVENT_EVIDENCE_PATHS)
            latest = mcp_summary_folds.fold_latest_event_for_process_status(latest)
        elif detail == "evidence":
            latest = mcp_summary_folds.dedupe_repeated_subtrees(latest)
        folded["latest_event"] = latest
    page_meta: dict[str, Any] = {}
    if detail == "evidence":
        # NF-2026-02256: bound the evidence sections; the cursor pages the rest.
        raw_card = result.get("task_card")
        bound_task = raw_card.get("task_id") if isinstance(raw_card, dict) else None
        paged = evidence_paging.page_evidence(
            folded,
            tool="aiworkhub_agent_task_status",
            task_id=str(bound_task or request_id),
            card_sha256=str((identity or {}).get("card_sha256", "")),
            cursor=cursor,
            sections=("task_card", "latest_event"),
        )
        if not paged.get("ok"):
            return _with_request_id_source(paged, request_id, source)
        folded.update(paged["document"])
        page_meta = paged["meta"]
    if identity is not None:
        folded.update(identity)
    if findings is not None:
        folded["review_findings_count"] = findings
    if detail == "brief":
        folded = mcp_summary_folds.brief_status_reply(folded)
        raw_latest = result.get("latest_event")
        successor = raw_latest.get("successor_request_id") if isinstance(raw_latest, dict) else None
        if successor:
            # NF-2026-02711/02411: a pointer row (dispatch_attached,
            # admission_relaunched) leads the poller to the live request.
            folded["successor_request_id"] = str(successor)[:_MAX_ECHOED_ID_CHARS]
        raw_card = result.get("task_card")
        if isinstance(raw_card, dict):
            # NF-2026-02241: reject depth and per-lens reviewer state, derived
            # as accept_review derives them, after the brief fold keeps them.
            folded.update(_card_review_state(raw_card))
    # NF-2026-02802: the one predicate's verdict, after every fold so none drops it.
    folded.update(_validation_failed_review_state(result.get("task_card")))
    folded["detail"] = detail
    requests = {
        "evidence": {"tool": "aiworkhub_agent_task_status", "request_id": request_id, "detail": "evidence"},
        "full": {"tool": "aiworkhub_agent_task_status", "request_id": request_id, "detail": "full"},
    }
    if detail == "brief":
        requests = {
            "summary": {"tool": "aiworkhub_agent_task_status", "request_id": request_id, "detail": "summary"},
            **requests,
        }
    folded.update(page_meta)
    if page_meta.get("continuation_cursor"):
        requests["evidence_next"] = {**requests["evidence"], "cursor": page_meta["continuation_cursor"]}
    folded["detail_request"] = requests
    return _with_accept_job(
        _with_request_id_source(folded, request_id, source), request_id, task_id, result
    )


# NF-2026-01988: process_launcher.MAX_LOG_TAIL_BYTES, mirrored so this default
# does not execute process_launcher (about 45 modules) at import; the import
# budget test asserts the two stay equal.
_COLLECT_RESULT_MAX_LOG_TAIL_BYTES = 65536


@mcp.tool()
def aiworkhub_agent_collect_result(
    request_id: str,
    max_log_bytes: int = _COLLECT_RESULT_MAX_LOG_TAIL_BYTES,
) -> dict[str, Any]:
    """READ-ONLY: collect bounded worker output and review-readiness evidence.

    Use this for one request's raw output and readiness; use
    aiworkhub_review_packet for the folded review evidence before deciding.

    Args:
        request_id: Id of the launched worker request to collect output for.
        max_log_bytes: Maximum bytes of worker log tail to return; defaults to the server's log-tail limit.
    """

    return process_launcher.default_manager().collect(request_id, max_log_bytes=max_log_bytes)


@mcp.tool()
@_serialize_task_lifecycle_write
def aiworkhub_agent_cancel_task(
    request_id: str,
    reason: str = "owner_cancelled",
) -> dict[str, Any]:
    """DUAL-GATED: terminate one exact process group recorded by this server.

    Args:
        request_id: Id of the launched worker request whose recorded process group is terminated.
        reason: Reason recorded for the cancellation; default owner_cancelled.
    """

    return process_launcher.default_manager().cancel(request_id, reason=reason)


@mcp.tool()
@_serialize_task_lifecycle_write
def aiworkhub_agent_retry_finalization(
    request_id: str,
    task_id: str,
    validation_lane: Literal["", "manager_host"] = "",
) -> dict[str, Any]:
    """COORDINATOR/WRITE-GATED: retry one retained finalization request.

    The provider/model is never launched again. The exact successful worker
    request, retained workspace, task identity and supervisor exit receipt are
    revalidated before deterministic validation/finalization is re-entered.
    A validation failure is eligible only when its durable reason is the
    operational ``validation_exec_scratch_unavailable`` condition; ordinary
    product/test failures remain non-retryable. A ``scope_rejected`` request is
    eligible: the re-run repeats the scope check and reaches review_ready only
    if the retained delta is now in scope (NF-2026-01345).

    ``validation_lane="manager_host"`` is the manager's explicit opt-in for a
    candidate whose declared validations failed only because the sandbox
    validation lane cannot execute them (NF-2026-01030). It makes any
    ``validation_failed``/``finalize_failed`` request whose retained candidate
    seal still verifies retryable, and re-runs the SAME declared commands with
    the validation route forced to the host backend. All pass -> the normal
    finalize path to review_ready; any failure -> ``validation_failed`` again,
    now with host receipts. The lane is never derived from candidate output.
    ``manager_host`` applies only to VS Code LM adapters: its forced backend is
    the editor-hosted one, which never runs a native CLI route outside its OS
    sandbox, so a request from a CLI adapter (e.g. ``claude_cli``) is refused up
    front with ``validation_lane_forbidden_for_adapter:<adapter>`` before any
    event write or card transition, leaving the request and card unchanged
    (NF-2026-01645).

    Args:
        request_id: Id of the retained worker request whose finalization is retried.
        task_id: Id of the task card that request belongs to.
        validation_lane: Empty (default) re-runs finalization normally; manager_host re-runs the declared validations on the host backend, for VS Code LM adapter requests only (other adapters are refused).
    """

    return process_launcher.default_manager().retry_finalization(
        request_id,
        task_id,
        validation_lane=validation_lane,
    )


@mcp.tool()
@_serialize_task_lifecycle_write
def aiworkhub_manager_review_hold_resolve(
    target_task_id: str,
    target_request_id: str,
    claim_epoch: str,
    candidate_sha256: str,
    lens: Literal["correctness", "security", "code_quality"],
    attempt_index: int,
    reviewer_task_id: str,
    reviewer_request_id: str,
    decision: Literal[
        "authorize_distinct_route_successor",
        "callback_reconcile",
        "retry_existing_attempt",
    ],
) -> dict[str, Any]:
    """MANAGER WRITE: resolve one exact durable reviewer-route hold.

    Every chain, candidate and retired-attempt identity is mandatory.  The
    action can only expose an already-recorded callback, authorize the one
    bounded distinct-route successor, or re-arm the exact pre-provider
    reviewer attempt after its operational blocker was repaired.  It never
    accepts the target and never relaunches its implementation worker.

    Args:
        target_task_id: Id of the implementation task under review whose reviewer route is held.
        target_request_id: Id of the implementation worker request under review.
        claim_epoch: Claim epoch identifying the held reviewer chain; it must match the recorded chain exactly.
        candidate_sha256: SHA-256 of the sealed candidate that reviewer chain examined; it must match the recorded value.
        lens: Review lens of the held chain: correctness, security or code_quality.
        attempt_index: Index of the retired reviewer attempt being resolved; it must match the recorded attempt.
        reviewer_task_id: Id of the reviewer task card of that retired attempt.
        reviewer_request_id: Id of the reviewer request of that retired attempt.
        decision: authorize_distinct_route_successor allows the one bounded successor on a distinct route; callback_reconcile exposes the already-recorded callback; retry_existing_attempt re-arms the exact pre-provider attempt once its operational blocker is repaired.
    """

    return process_launcher.default_manager().resolve_review_route_hold(
        target_task_id=target_task_id,
        target_request_id=target_request_id,
        claim_epoch=claim_epoch,
        candidate_sha256=candidate_sha256,
        lens=lens,
        attempt_index=attempt_index,
        reviewer_task_id=reviewer_task_id,
        reviewer_request_id=reviewer_request_id,
        decision=decision,
    )


_MAX_DISPOSE_BATCH_ITEMS = 32
_DISPOSE_ITEM_FIELDS = (
    "finding_id", "disposition", "counter_evidence", "reason", "reviewer_request_id",
)


def _dispose_findings_batch(
    findings: list[dict[str, Any]],
    *,
    task_id: str,
    request_id: str,
    reviewer_request_id: str,
    top_level: dict[str, str],
) -> dict[str, Any]:
    """Dispose each item through the one single-finding path (NF-2026-02821).

    The batch shape is refused by name before anything is written. After that
    every item stands alone: a malformed, refused or raising item fails only
    itself, and ``results`` keeps the order of ``findings``.
    """
    conflicting = sorted(name for name, value in top_level.items() if value)
    if conflicting:
        return {"ok": False, "error": "batch_top_level_fields_set:" + ",".join(conflicting)}
    if not findings:
        return {"ok": False, "error": "batch_empty"}
    if len(findings) > _MAX_DISPOSE_BATCH_ITEMS:
        return {
            "ok": False,
            "error": "batch_too_large",
            "items": len(findings),
            "max_items": _MAX_DISPOSE_BATCH_ITEMS,
        }
    manager = process_launcher.default_manager()

    def _dispose(item: Any) -> dict[str, Any]:
        if not isinstance(item, dict):
            return {"ok": False, "error": "batch_item_not_an_object"}
        unknown = sorted(str(name) for name in set(item) - set(_DISPOSE_ITEM_FIELDS))
        if unknown:
            return {"ok": False, "error": ("batch_item_unknown_field:" + ",".join(unknown))[:300]}
        values = {
            name: "" if item.get(name) is None else item[name] for name in _DISPOSE_ITEM_FIELDS
        }
        for name, value in values.items():
            if not isinstance(value, str):
                return {"ok": False, "error": f"batch_item_field_not_a_string:{name}"}
        for name in ("finding_id", "disposition"):
            if not values[name]:
                return {"ok": False, "error": f"review_finding_disposition_{name}_required"}
        values["reviewer_request_id"] = values["reviewer_request_id"] or reviewer_request_id
        try:
            return manager.dispose_review_finding(
                task_id=task_id, request_id=request_id, **values
            )
        except Exception as exc:  # noqa: BLE001 -- earlier items are already stored
            return {"ok": False, "error": f"batch_item_failed:{type(exc).__name__}"}

    # Sequential on purpose: every item writes the same card's receipt store in
    # its own BEGIN IMMEDIATE transaction, so parallel items would only contend
    # for that one SQLite writer (and run their reproductions side by side).
    results = [_dispose(item) for item in findings]
    failed = sum(1 for result in results if result.get("ok") is not True)
    return {"ok": failed == 0, "results": results, "failed": failed}


@mcp.tool()
@_serialize_task_lifecycle_write
def aiworkhub_manager_review_finding_dispose(
    task_id: str,
    request_id: str,
    reviewer_request_id: str,
    finding_id: str = "",
    disposition: Literal["confirmed", "dismissed", "debt", ""] = "",
    counter_evidence: str = "",
    reason: str = "",
    findings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """MANAGER WRITE: record one audited disposition of one reviewer finding.

    ``dismissed`` needs non-empty ``counter_evidence`` and lifts that
    finding's ``refinement_required`` blocker at accept. A HIGH finding may
    only be dismissed, and its counter_evidence must cite the contract (a
    path:line or card:/kb: quote; otherwise
    review_finding_disposition_contract_citation_required); the receipt is
    manager_signed. A CRITICAL finding can never be disposed. A replay is idempotent; changing
    a disposition needs a ``reason`` and keeps the prior receipt in history.
    Frozen once the target is accepted. Bound server-side to the reviewer
    receipt and candidate digest; never edits the report or accepts the target.

    ``debt`` keeps a LOW defect as technical debt: it lifts that finding's
    blocker and the accept files one technical_debt NeedFix for it. It needs a
    ``reason`` and low_confirmed_is_debt=true in the canonical
    .aiworkhub/quality.json; otherwise debt_disposition_not_allowed:<reason>.

    Reproduction runs only on dismissal. When the finding's reproduction is a
    spec (pytest:<node> or probe:<source>) and the disposition is dismissed,
    the coordinator first runs it in the validation sandbox on the candidate
    and on its base, and stores the signed receipt with the disposition. A
    confirmed disposition needs no proof and never runs it. Only
    a failed test, or a probe's assertion failure or explicit exit 1, counts as
    failed; any other error is unrunnable. A reproduced finding can be
    dismissed only when counter_evidence cites the contract as for HIGH
    (manager_signed); otherwise review_finding_reproduced_not_dismissable and
    nothing is stored. not_reproduced or pre_existing may replace
    counter_evidence for a LOW/MEDIUM finding (HIGH still needs the citation,
    CRITICAL never); unrunnable changes nothing. A replay reuses the stored
    receipt.

    Args:
        task_id: Id of the target task card whose reviewer finding is being disposed.
        request_id: Id of the target worker request the reviewer examined.
        reviewer_request_id: Id of the verified reviewer request that reported the finding; it must be bound to the target request.
        finding_id: Id of the reviewer finding to dispose, e.g. reviewer:<lens>:<id>. Required unless findings is given.
        disposition: confirmed keeps the finding as a real defect; dismissed rejects it, needs counter_evidence, and lifts that finding's refinement_required blocker at accept (HIGH needs a contract citation; CRITICAL never); debt keeps a LOW defect as technical debt, needs a reason and the repository's low_confirmed_is_debt policy. Required unless findings is given.
        counter_evidence: Evidence that the finding is wrong; must be non-empty when disposition is dismissed, unless a not_reproduced or pre_existing reproduction receipt stands in for a LOW/MEDIUM finding.
        reason: Free-text reason recorded with the disposition; required to change an existing disposition.
        findings: Dispose several findings in one call: up to 32 items {finding_id, disposition, counter_evidence?, reason?, reviewer_request_id? (defaults to the top-level one)}; the four top-level finding fields must then be empty. Each item passes the same gates alone, so one refusal fails only that item. Reply: {ok, results (one reply per item, in order), failed (count)}.
    """

    if findings is not None:
        return _dispose_findings_batch(
            findings,
            task_id=task_id,
            request_id=request_id,
            reviewer_request_id=reviewer_request_id,
            top_level={
                "finding_id": finding_id,
                "disposition": disposition,
                "counter_evidence": counter_evidence,
                "reason": reason,
            },
        )
    if not finding_id or not disposition:
        missing = "disposition" if finding_id else "finding_id"
        return {"ok": False, "error": f"review_finding_disposition_{missing}_required"}
    return process_launcher.default_manager().dispose_review_finding(
        task_id=task_id,
        request_id=request_id,
        reviewer_request_id=reviewer_request_id,
        finding_id=finding_id,
        disposition=disposition,
        counter_evidence=counter_evidence,
        reason=reason,
    )


@mcp.tool()
def aiworkhub_agent_accept_preview(
    request_id: str = "",
    task_id: str = "",
    requested_risk_tier: str | None = None,
    reviewer_request_ids: list[str] | None = None,
    confirm_high_risk: bool = False,
    confirm_destructive_change: bool = False,
    manager_correction: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """READ-ONLY: what would block aiworkhub_agent_accept_review right now, before any work.

    Use this for the cheap accept blockers of one candidate; use
    aiworkhub_review_packet for that candidate's full review evidence.

    Measured 2026-09-08: 49 of 159 accept attempts (31%) failed on a blocker
    that was knowable in advance -- a required lens still running, a target not
    yet review_ready, an approval not given -- but only after the combined tree
    had been materialized and two validation runs paid for. This folds exactly
    those cheap blockers and writes nothing.

    A clear preview is NOT an acceptance and NOT a promise of one. The
    expensive half -- combined tree, declared validations, mechanical gate,
    reviewer receipt verification by request id -- runs only in aiworkhub_agent_accept_review
    and can still refuse. ``blocked`` False means only that nothing cheap is
    refusing yet. Leave ``requested_risk_tier`` unset to read the tier the
    finalizer measured; an explicit value can only raise it.

    Args:
        request_id: Id of the worker request to accept; it must be in review_ready state. Omit to resolve the card's current review request from task_id (the reply's request_id_source says which).
        task_id: Id of the task card that request belongs to; required.
        requested_risk_tier: Risk tier to review at; omit to use the tier the finalizer measured for this candidate. An explicit value can only raise the tier, never lower it.
        reviewer_request_ids: Reviewer request ids to verify; omit to use every verified reviewer bound to this request and task, and pass [] to exclude all reviewers.
        confirm_high_risk: Set true to give the explicit human approval that high or critical risk tiers require; default false.
        confirm_destructive_change: Set true to accept a candidate whose diff failed a destructive-change check; otherwise accept is refused with destructive_diff_requires_manager_confirmation. Default false.
        manager_correction: The same correction object aiworkhub_agent_accept_review takes; validated read-only and reported under manager_correction (ok, error naming accept's exact refusal, implicitly_confirmed_finding_ids the accept would confirm); omit for an unchanged preview.
    """

    resolved, source, refusal = _request_id_for_tool(
        request_id, task_id, prefer="review", tool="aiworkhub_agent_accept_preview",
        require_task_id=True,
    )
    if refusal is not None:
        return refusal
    result = process_launcher.default_manager().accept_preview(
        resolved,
        task_id,
        requested_risk_tier=requested_risk_tier,
        reviewer_request_ids=reviewer_request_ids,
        confirm_high_risk=confirm_high_risk,
        confirm_destructive_change=confirm_destructive_change,
        manager_correction=manager_correction,
    )
    from . import host_job

    held = host_job.gate_refusal(task_id, resolved, manager_correction=manager_correction)
    if held is not None and isinstance(result, dict):  # NF-2026-01018: the host check
        blocker = {"kind": held["error"], "detail": held.get("detail"), "job_id": held.get("job_id")}
        result = {**result, "blocked": True, "blockers": [*(result.get("blockers") or []), blocker]}
    return _with_request_id_source(result, resolved, source)


# NF-2026-02530: the accept docstring names which confirmed findings a
# manager_correction may lift by RENDERING quality_evidence's one policy table
# into this sentinel, never by restating it. Applied below ``@mcp.tool`` so the
# registered description already carries the rendered text.
_MANAGER_CORRECTION_LENS_POLICY_SENTINEL = "@@MANAGER_CORRECTION_LENS_POLICY@@"


def _render_manager_correction_lens_policy(func: Any) -> Any:
    func.__doc__ = (func.__doc__ or "").replace(
        _MANAGER_CORRECTION_LENS_POLICY_SENTINEL,
        quality_evidence.manager_correction_policy_text(),
    )
    return func


# NF-2026-01626: heartbeats ``notifications/progress`` to a caller that sent a
# progressToken, and takes the accept lock (NF-2026-02587) inside -- after the in-flight
# probe -- instead of around the whole call.
@mcp.tool(report_progress=True)
@_render_manager_correction_lens_policy
def aiworkhub_agent_accept_review(
    request_id: str,
    task_id: str,
    confirm_destructive_change: bool = False,
    requested_risk_tier: str | None = None,
    risk_signals: list[RiskSignal] | None = None,
    reviewer_reports: list[dict[str, Any]] | None = None,
    reviewer_request_ids: list[str] | None = None,
    confirm_high_risk: bool = False,
    manager_correction: dict[str, Any] | None = None,
    hand_promotion: dict[str, Any] | None = None,
    include_card: CardInclude = "none",
    lesson_candidate: str | None = None,
    promote_ai_memory: bool = False,
    extra_evidence_ids: list[str] | None = None,
    no_new_lesson_reason: str | None = None,
    auto_commit: bool = True,
    commit_message: str | None = None,
    restart_accept_job_id: str = "",
    detach: bool = False,
    detail: ReplyDetail = "summary",
) -> dict[str, Any]:
    """COORDINATOR/WRITE-GATED: accept one ``review_ready`` request, phase 2.

    Re-runs scope, required-output, and validation gates against the
    retained isolated worktree, compares every changed path's hash against
    the ones recorded when the request first reached review, and only then
    promotes into the canonical repo and finalizes the task as done. Any
    precondition or revalidation failure leaves the canonical repo untouched
    and the task in review. Idempotent: accepting the same already-finished
    request again returns ``already_accepted`` instead of re-promoting.
    Medium-and-higher risk profiles also validate a fresh canonical+candidate
    combined tree and require strict reviewer findings; high/critical review
    requires an explicit ``confirm_high_risk`` decision.

    ``manager_correction`` -- unset by default -- accepts the sealed candidate
    PLUS a manager patch instead of rejecting it; the patch shape, the
    ``finding_ids`` kinds, ``manager_measured``, ``allowed_writes_amendment``,
    the correctable lens/severity policy and every
    ``manager_correction_invalid:<reason>`` refusal are in that parameter's
    entry. The patch is validated before any promotion or state change; the
    declared validations and the mechanical gate then run on the CORRECTED
    bytes, those are the bytes promoted, and the accepted-outcome receipt
    binds the patch digest with the candidate and corrected hashes.

    ``hand_promotion`` -- unset by default -- finishes a review-first card
    whose candidate the manager already committed by hand (NF-2026-02524), so
    its dependents become ready; no commit is made and the receipt carries
    ``hand_promotion``. Its commit rules and ``hand_promotion_*`` refusals are
    in that parameter's entry.

    A successful reply is the receipt (``aiworkhub.accept_review_receipt.v1``):
    promoted_paths, reviewer_finalization, acceptance_evidence_record,
    accepted_outcome_receipt, needfix_closure, learning_commit_owed, plus the
    finalized card's status and card_sha256/card_bytes. ``include_card`` =
    none (default) | summary | full adds the card view. Errors are unchanged.

    ``lesson_candidate`` / ``no_new_lesson_reason`` -- both unset by default,
    and the reply is then exactly as before -- close this decision's learning
    out in the same call, AFTER the accept landed, and never undo the accept
    (see those parameters' entries). ``commit`` (``accept_commit``) is the
    auto_commit result; a skip or failure never undoes the accept.

    Args:
        request_id: Id of the worker request to accept; it must be in review_ready state.
        task_id: Id of the task card that request belongs to.
        confirm_destructive_change: Set true to accept a candidate whose diff failed a destructive-change check; otherwise accept is refused with destructive_diff_requires_manager_confirmation. Default false.
        requested_risk_tier: Risk tier to review at; omit to use the tier the finalizer measured for this candidate. An explicit value can only raise the tier, never lower it.
        risk_signals: Extra risk signals to add to those derived from the candidate diff; they can only tighten review.
        reviewer_reports: Optional reviewer report objects; normally omitted because acceptance verifies reviewer receipts by request id (see reviewer_request_ids).
        reviewer_request_ids: Reviewer request ids to verify; omit to use every verified reviewer bound to this request and task, and pass [] to exclude all reviewers.
        confirm_high_risk: Set true to give the explicit human approval that high or critical risk tiers require; default false.
        manager_correction: Accept the sealed candidate PLUS a manager patch instead of rejecting it; unset (the default) means a plain accept with every other behaviour unchanged. Shape {"patch": <unified diff>, "finding_ids": [<id>, ...], "reason": str, "allowed_writes_amendment": [<exact repo-relative path>, ...], "manager_measured": {...}}; allowed_writes_amendment and manager_measured are optional. Each finding_ids entry is one of: reviewer:<lens>:<id> lifts the refinement_required blocker of a correctable reviewer finding (no separate dispose call: naming an undisposed finding confirms it, recorded with reason confirmed_by_manager_correction; a dismissed one is refused); manager:<repo-relative path>@<sha256> is evidence the manager's own gate or test run measured, in .scratch/ or .aiworkhub/runtime/ of the canonical repo, which lifts no finding and only lets the correction ride instead of a rework round; validation:<index>, for a validation_failed candidate, is the failed declared-validation row it repairs (a row that did not fail is refused by name). manager_measured is {"command": str, "failing_output": str}, both non-empty and capped at 1000 and 4000 characters, for a failure the manager measured itself, such as a red neighbour or validation test no reviewer flagged; it lifts no reviewer blocker, lets finding_ids be empty, and its canonical-JSON sha256 is recorded as manager_measured_sha256; any other shape refuses manager_measured_invalid. The patch is validated before any promotion or state change and refuses with manager_correction_invalid:<reason> when the manager is unverified, the patch does not apply to the sealed candidate bytes, a touched path is outside the card's allowed_writes or not part of the candidate, no finding is named and no manager_measured is given, or a named finding is dismissed (finding_dismissed:<id>), critical (finding_blocking_severity) or not correctable. Correctable confirmed reviewer findings, by lens and severity: @@MANAGER_CORRECTION_LENS_POLICY@@. Any other pair refuses finding_lens_not_correctable:<id>:lens=<lens>:severity=<severity>:policy=<id>, plus :requires=confirm_high_risk when only that confirmation is missing. allowed_writes_amendment (NF-2026-02241) lets the patch also touch those exact repo-relative paths, e.g. a neighbour test the accept revalidation showed red (a red neighbour can also be corrected via manager_measured): every amended path must be touched by the patch and obey the allowed_writes path rules (allowed_writes_amendment_* refusals otherwise); a path outside the candidate is patched against its canonical bytes and promoted with it; after the accept lands the paths are added to the card's allowed_writes, add-only, and the reply names them under allowed_writes_amendment; without the key a path outside allowed_writes is refused as before.
        hand_promotion: Finish a review-first candidate you already committed to canonical by hand (NF-2026-02524), so its dependents become ready: {"commit_sha": <sha>, "reason": str}; unset (the default) is a normal accept, and it is exclusive with manager_correction. Under the same lock, in-flight marker, request/claim/review-state checks and the same reviewer/risk fold (confirm_high_risk, confirm_destructive_change, blocking findings, required lenses) as a normal accept, a verified manager's commit must be an ancestor of HEAD newer than the request's base, every path it changed against its first parent must be inside allowed_writes, and every such path clean against HEAD by git's own filters, so canonical bytes equal HEAD; nothing is promoted or committed, and the receipt carries hand_promotion {commit_sha, reason, actor, commit_paths}. Refusals: hand_promotion_reason_required, hand_promotion_with_manager_correction, hand_promotion_commit_not_on_canonical, hand_promotion_commit_not_after_base, hand_promotion_base_oid_unreadable, hand_promotion_manager_unverified:<reason>, hand_promotion_path_outside_allowed_writes:<path>, hand_promotion_canonical_dirty:<path>.
        include_card: none (default), summary or full; adds that view of the finalized card to the reply.
        lesson_candidate: Lesson text to commit for this decision in the same call, AFTER the accept landed; omit (the default) to commit the lesson separately and leave the reply exactly as before. With optional promote_ai_memory and extra_evidence_ids it runs aiworkhub_manager_learning_commit for this request and returns its reply under learning_commit. Passed together with no_new_lesson_reason it is refused (learning_inline_conflict). A failed close-out never undoes the accept: ok stays true, the failure is reported under its own key, and learning_commit_owed stays in the reply.
        promote_ai_memory: Set true together with lesson_candidate to also promote the lesson to AI memory; refused without a lesson, before anything changes. Default false.
        extra_evidence_ids: Additional evidence ids to cite with the lesson; only used together with lesson_candidate.
        no_new_lesson_reason: Instead of a lesson, record why none is owed (one of learning_commit_store.NO_NEW_LESSON_REASONS: duplicate_of_recorded_lesson, no_generalizable_cause, mechanical_change_only, evidence_insufficient or decision_not_about_code); the disposition is returned under learning_disposition. An unknown reason, or one passed together with lesson_candidate (learning_inline_conflict), is refused before anything changes.
        auto_commit: Default true: after a successful accept, git-commit exactly the receipt's promoted_paths (hooks run; never amend, push or --no-verify) and report it under commit (accept_commit), {state: committed|skipped|failed, sha?, reason?, paths, message_subject}; a skip or failure never undoes the accept. False leaves the commit to you.
        commit_message: Commit message to use instead of the generated "<fix|feat>(<topic>): <title>"; the Resolves/AIWorkHub-Task/AIWorkHub-Request and aiworkhub.commitTrailer trailers are still appended.
        restart_accept_job_id: Restart a detached accept after its refusal with the parameters stored under this accept_job_id: pass only request_id and task_id with it, any other non-default parameter is refused (accept_job_restart_params_conflict). A stored success or a validating job is reported, never re-run. Omit for a normal accept.
        detach: Default false: the call returns when the accept is done. True starts (or reports) one background accept job per request/task and replies at once with {accept_job_id, state: validating|done, outcome?}; the outcome also arrives as a callback wake, and an identical re-call returns the job state or the stored receipt. Refusals that need no validation, hand_promotion and inline reviewer_reports still answer synchronously.
        detail: summary (default) folds reviewer_finalization, acceptance_evidence_record and accepted_outcome_receipt of a successful receipt to their id fields, each listed under folded_sections as {bytes, sha256}; full returns the whole receipt. Refusals and errors are identical under both; any other value is refused before the accept runs.
    """

    if restart_accept_job_id:
        # NF-2026-02827: nothing is bound yet, so locals() is exactly the call.
        given = dict(locals())
        return _restart_stored_accept(
            restart_accept_job_id, request_id, task_id,
            conflicts=[
                name for name, default in _ACCEPT_REVIEW_DEFAULTS.items() if given[name] != default
            ],
        )
    # Refuse a bad render mode or a contradictory learning close-out BEFORE the
    # accept runs: checking afterwards would answer ``ok: False`` for a promotion
    # that already landed and throw the receipt away.
    refusal = (
        _detail_refusal(detail, _REPLY_DETAIL_MODES)
        or _include_card_refusal(include_card)
        or _learning_closeout_refusal(
            lesson_candidate=lesson_candidate,
            promote_ai_memory=promote_ai_memory,
            no_new_lesson_reason=no_new_lesson_reason,
        )
    )
    if refusal is not None:
        return refusal
    from . import host_job

    # NF-2026-01018: a registered host check holds the accept until a gating job
    # finished green on this exact candidate digest; answered before detach.
    held = host_job.gate_refusal(task_id, request_id, manager_correction=manager_correction)
    if held is not None:
        return held
    manager = process_launcher.default_manager()
    if detach:
        # NF-2026-02739: opt-in detached accept; the job runs this very call
        # with detach=false (accept_job), so every gate below is unchanged.
        from . import accept_job

        call: dict[str, Any] = dict(
            request_id=request_id, task_id=task_id,
            confirm_destructive_change=confirm_destructive_change,
            requested_risk_tier=requested_risk_tier, risk_signals=risk_signals,
            reviewer_reports=reviewer_reports, reviewer_request_ids=reviewer_request_ids,
            confirm_high_risk=confirm_high_risk, manager_correction=manager_correction,
            hand_promotion=hand_promotion, include_card=include_card,
            lesson_candidate=lesson_candidate, promote_ai_memory=promote_ai_memory,
            extra_evidence_ids=extra_evidence_ids, no_new_lesson_reason=no_new_lesson_reason,
            auto_commit=auto_commit, commit_message=commit_message, detail=detail,
        )
        return accept_job.detached_accept(
            core.repo_root(), manager, call,
            run=lambda: aiworkhub_agent_accept_review(**call),
            in_flight=lambda: _accept_in_flight_refusal(manager, request_id, task_id),
        )
    # NF-2026-01626: a duplicate of an accept that is still validating learns
    # what the in-flight marker already says here, before any accept lock,
    # instead of queueing on its card lock. This read is an early answer, never
    # the authority: ``accept_review`` claims the marker itself, so a manager
    # whose marker cannot be read here still reaches it.
    in_flight = _accept_in_flight_refusal(manager, request_id, task_id)
    if in_flight is not None:
        # NF-2026-02425: refused before any phase ran, so no phase was reached.
        return {**in_flight, process_launcher_accept_review.ACCEPT_PHASE_SECONDS_KEY: {}}
    # NF-2026-02425: per-phase wall-clock seconds, refusals included. ``accept_review``
    # spans the sub-phases it reports itself, so its remainder is the unattributed part.
    phase_key = process_launcher_accept_review.ACCEPT_PHASE_SECONDS_KEY
    accept_phase = process_launcher_accept_review.accept_phase
    with_residual = process_launcher_accept_review.phases_with_unattributed
    recorded_phases = process_launcher_accept_review.accept_phases_recorded()
    promotion_section_bound = process_launcher_accept_review.promotion_section_bound
    # NF-2026-02659: wait a bounded time for another accept of THIS card, never
    # silently for hours.  NF-2026-02661: accepts of other cards are not waited
    # on here; they validate concurrently and serialize only from promotion
    # through the accept commit, in ``section``.  NF-2026-02825: a detached
    # accept job has no caller to answer, so on its own thread it waits for the
    # claim and the section without bound, like the auto-accept lane, instead of
    # discarding the validation it already ran.
    from . import accept_job

    lock_wait = None if accept_job.in_detached_job() else ACCEPT_LOCK_WAIT_SECONDS
    claim = _AcceptLockClaim(task_id, lock_wait)
    if claim.busy is not None:
        return {**claim.busy, phase_key: {}}
    section = _CanonicalTreeSection(task_id, lock_wait)
    commit_enabled = auto_commit and hand_promotion is None
    with claim, _TaskAcceptRegistration(task_id), section, recorded_phases as phases:
        accept_started = process_launcher_accept_review.accept_total_started()
        snapshot_root = core.repo_root()
        # NF-2026-02661: the snapshot the accept commit is judged against is
        # retaken INSIDE the canonical-tree section, when the bound hook enters
        # it right before this accept promotes, so snapshot -> promote -> commit
        # is one exclusive unit: another accept's promoted-but-uncommitted
        # paths can never be in it. The unlocked snapshot taken here serves
        # only a manager that promotes without entering the bound section.
        with accept_phase("snapshot_before_accept"):
            snapshots = [
                accept_commit.snapshot_before_accept(snapshot_root, auto_commit=commit_enabled)
            ]
        entered_by_hook: list[bool] = []

        def _enter_section_then_snapshot() -> dict[str, Any] | None:
            # NF-2026-01018: a gating host job started while this accept validated
            # still holds the promotion; checked before the section is entered.
            held = host_job.gate_refusal(task_id, request_id, manager_correction=manager_correction)
            if held is not None:
                return held
            refusal = section.enter()
            if refusal is None and not entered_by_hook:
                entered_by_hook.append(True)
                with accept_phase("snapshot_before_accept"):
                    snapshots.append(
                        accept_commit.snapshot_before_accept(
                            snapshot_root, auto_commit=commit_enabled
                        )
                    )
            return refusal

        with (
            accept_phase(process_launcher_accept_review.ACCEPT_CONTAINER_PHASE),
            promotion_section_bound(_enter_section_then_snapshot),
        ):
            if hand_promotion is None:
                result = manager.accept_review(
                    request_id,
                    task_id,
                    confirm_destructive_change=confirm_destructive_change,
                    requested_risk_tier=requested_risk_tier,
                    risk_signals=risk_signals,
                    reviewer_reports=reviewer_reports,
                    reviewer_request_ids=reviewer_request_ids,
                    confirm_high_risk=confirm_high_risk,
                    manager_correction=manager_correction,
                )
            else:
                # NF-2026-02524: ProcessManager.accept_review has a fixed
                # signature; this entry runs the same implementation (same lock,
                # marker and checks) with the hand-promotion payload, and every
                # accept parameter is handed on, none dropped.
                result = process_launcher_accept_review.accept_review_hand_promotion(
                    manager,
                    request_id,
                    task_id,
                    hand_promotion=hand_promotion,
                    confirm_destructive_change=confirm_destructive_change,
                    requested_risk_tier=requested_risk_tier,
                    risk_signals=risk_signals,
                    reviewer_reports=reviewer_reports,
                    reviewer_request_ids=reviewer_request_ids,
                    confirm_high_risk=confirm_high_risk,
                    manager_correction=manager_correction,
                )
        if not isinstance(result, dict) or not result.get("ok"):
            if not isinstance(result, dict):
                return result
            return {**result, phase_key: with_residual(phases, accept_started)}
        receipt: dict[str, Any] = {"schema_id": "aiworkhub.accept_review_receipt.v1", **result}
        _with_runtime_generation(receipt)  # NF-2026-02495
        # The accept reply never carried the card; its identity is one bounded
        # read, best-effort so a read failure cannot fail an accept that landed.
        try:
            card = task_store.get_task(core.repo_root(), task_id)
        except (task_store.TaskStoreError, OSError, ValueError, TypeError):
            card = None
        if isinstance(card, dict):
            receipt["status"] = card.get("status")
            receipt["worker_status"] = card.get("worker_status")
            receipt.update(_card_identity(card))
            view = _card_view(card, include_card)
            if view is not None:
                receipt["card"] = view
        receipt["include_card"] = include_card
        # NF-2026-02703: the accept is committed; settle this card's leased
        # callback batch (best-effort, never fails the accept).
        with accept_phase("settle_callbacks"):
            receipt.update(core.settle_callbacks_after_decision(task_id))
        with accept_phase("commit_promoted"):
            # NF-2026-02661: the commit runs inside the canonical-tree section
            # the promotion entered, against the snapshot taken there. An ok
            # reply whose promotion never entered it (a manager without the
            # bound hook) enters it here, bounded like the promotion, and a
            # busy section fails closed: never an ok reply with the promoted
            # bytes left uncommitted. With no promoted path commit_promoted
            # runs no git and needs no section.
            if hand_promotion is not None:
                # A hand promotion's bytes are already committed: no commit is made.
                receipt["commit"] = {
                    "state": "skipped",
                    "reason": "hand_promotion_already_committed",
                    "paths": [],
                    "message_subject": "",
                }
            else:
                busy = section.enter() if receipt.get("promoted_paths") else None
                if busy is not None:
                    return {
                        **busy,
                        "ok": False,
                        "error": "accept_commit_section_busy",
                        "phase": "accept_commit",
                        "hint": "the accept landed and its promoted paths are on the"
                        " canonical tree uncommitted: another accept holds the"
                        " canonical-tree section; commit promoted_paths by hand",
                        "accept_landed": True,
                        "request_id": request_id,
                        "promoted_paths": list(receipt.get("promoted_paths") or []),
                        "commit": {
                            "state": "failed",
                            "reason": "canonical_section_busy",
                            "paths": list(receipt.get("promoted_paths") or []),
                            "message_subject": "",
                        },
                        phase_key: with_residual(phases, accept_started),
                    }
                receipt["commit"] = accept_commit.commit_promoted(
                    snapshots[-1], receipt, card if isinstance(card, dict) else None,
                    task_id=task_id, request_id=request_id, commit_message=commit_message,
                )
                # NF-2026-02904: queue the background POSIX replay of the accept
                # commit; it never waits and never changes this reply.
                core.schedule_posix_replay_after_accept(
                    task_id, request_id, receipt["commit"],
                    card if isinstance(card, dict) else None,
                )
        # Promotion and commit are done: leave the section before the close-out.
        section.leave()
        from . import accept_overlap_steer  # NF-2026-02998: best effort, shared helper

        receipt["overlap_steering"] = accept_overlap_steer.steer_after_accept(
            core.repo_root(), receipt, task_id=task_id, request_id=request_id
        )
        receipt[phase_key] = with_residual(phases, accept_started)
        closed_out = _with_learning_closeout(
            receipt,
            task_id=task_id,
            request_id=request_id,
            lesson_candidate=lesson_candidate,
            promote_ai_memory=promote_ai_memory,
            extra_evidence_ids=extra_evidence_ids,
            no_new_lesson_reason=no_new_lesson_reason,
            default_clean_accept=True,
        )
        # NF-2026-01021: compacted last, after commit and learning close-out read
        # the full receipt; only an ok receipt folds.
        return _reply_at_detail(
            closed_out, detail, manager_reply_compact.compact_accept_receipt
        )


def _restart_stored_accept(
    accept_job_id: str, request_id: str, task_id: str, conflicts: Sequence[str] = ()
) -> dict[str, Any]:
    """Restart a detached accept by id: the tool's and the bootstrap recovery's one path."""
    from . import accept_job

    return accept_job.restart_accept(
        core.repo_root(), accept_job_id, request_id, task_id,
        conflicts=conflicts,
        manager=process_launcher.default_manager,
        run=lambda stored: aiworkhub_agent_accept_review(**stored),
        in_flight=lambda manager: _accept_in_flight_refusal(manager, request_id, task_id),
    )


# NF-2026-02827: what "every other parameter at its default" means for
# ``restart_accept_job_id``, read from the one signature, never restated.
_ACCEPT_REVIEW_DEFAULTS: dict[str, Any] = {
    name: parameter.default
    for name, parameter in inspect.signature(aiworkhub_agent_accept_review).parameters.items()
    if parameter.default is not inspect.Parameter.empty and name != "restart_accept_job_id"
}


# NF-2026-02518: the packet bound close_card builds its own decision under. It
# never leaves the process, so it is sized for no gate evidence section to be
# dropped before the red fold reads it; a drop that still happens reads as red.
_CLOSE_CARD_TOOL = "aiworkhub_manager_close_card"
_CLOSE_CARD_PACKET_MAX_BYTES = 4 * 1024 * 1024


def _close_card_receipt(reply: dict[str, Any]) -> dict[str, Any]:
    """The compact fields of one accept receipt that close_card returns by default."""
    commit = reply.get("commit")
    promoted = reply.get("promoted_paths")
    compact: dict[str, Any] = {
        "status": reply.get("status"),
        "promoted_path_count": len(promoted) if isinstance(promoted, list) else 0,
        "commit_sha": commit.get("sha") if isinstance(commit, dict) else None,
        "needfix_closure": reply.get("needfix_closure"),
    }
    if reply.get("already_accepted"):
        compact["already_accepted"] = True
    return compact


# NF-2026-02518: report_progress like the accept tool it may run; the accept
# itself takes the in-flight probe and the per-task accept scope, so this tool
# holds no lock of its own while it reads the packet.
@mcp.tool(report_progress=True)
def aiworkhub_manager_close_card(
    task_id: str,
    request_id: str = "",
    confirm_high_risk: bool = False,
    no_new_lesson_reason: str = "",
    lesson_candidate: str = "",
    include_receipt: bool = False,
) -> dict[str, Any]:
    """COORDINATOR/WRITE-GATED: accept one green ``review_ready`` candidate in ONE call, or name what is red.

    Folds aiworkhub_review_packet, aiworkhub_agent_accept_preview and
    aiworkhub_agent_accept_review into one call. It builds the review packet,
    reads its decision section and injected preview, and computes red items
    from those facts only: preview blockers, undisposed reviewer findings and
    process_limit observations, validation rows that are not green, missing or
    dropped, a card that is not ``review_ready``, an unknown risk tier, and a
    high/critical tier without ``confirm_high_risk=true``. Any red item: nothing
    changes; the reply is ``closed: false``, ``red`` (id, kind, one-line reason
    each) and ``next_calls`` -- the packet's prefilled
    aiworkhub_manager_review_finding_dispose, aiworkhub_agent_accept_review and
    aiworkhub_task_reject_review calls. No red item: it runs
    aiworkhub_agent_accept_review once, with ``confirm_high_risk`` taken only
    from this caller (the packet prefill is ignored), never a manager
    correction and never a finding disposition; accept still re-runs its full
    fold, and its refusal comes back as ``closed: false`` with its own
    ``error``. A card already done is passed straight to that accept, which
    answers ``already_accepted``.

    The accepted reply is ``closed: true`` with task_id, request_id, status,
    promoted_path_count, commit_sha and needfix_closure; ``include_receipt``
    adds the full accept receipt under ``receipt``.

    Args:
        task_id: Id of the task card to close; required.
        request_id: Id of the worker request to accept; omit to resolve the card's current review request (the reply's request_id_source says which).
        confirm_high_risk: Set true to give the explicit human approval that high or critical risk tiers require; default false. Never inferred from the packet.
        no_new_lesson_reason: Optional: why no lesson is owed for this decision (duplicate_of_recorded_lesson, no_generalizable_cause, mechanical_change_only, evidence_insufficient or decision_not_about_code); recorded after the accept lands. Refused together with lesson_candidate.
        lesson_candidate: Optional lesson text to commit for this decision after the accept lands.
        include_receipt: Set true to add the full accept receipt under receipt; default false.
    """

    resolved, source, refusal = _request_id_for_tool(
        request_id, task_id, prefer="review", tool=_CLOSE_CARD_TOOL, require_task_id=True,
    )
    if refusal is not None:
        return {**refusal, "closed": False}
    identity = {
        "tool": _CLOSE_CARD_TOOL,
        "task_id": task_id,
        "request_id": resolved,
        "request_id_source": source,
    }
    try:
        packet: Any = _review_packet_one(resolved, task_id, _CLOSE_CARD_PACKET_MAX_BYTES)
    except Exception as exc:  # noqa: BLE001 -- an unreadable packet is red, never a pass
        packet = {"ok": False, "error": f"review_packet_raised:{type(exc).__name__}"}
    fold = completion_inbox.close_card_red_items(
        packet, request_id=resolved, task_id=task_id, confirm_high_risk=bool(confirm_high_risk),
    )
    if not fold["green"] and not fold["already_closed"]:
        return {
            "ok": True,
            "closed": False,
            **identity,
            "status": fold["status"],
            "red": fold["red"],
            "next_calls": fold["next_calls"],
        }
    # NF-2026-01021: close_card reads the full receipt (_close_card_receipt,
    # include_receipt); it compacts its own reply, never the accept's.
    reply = aiworkhub_agent_accept_review(
        request_id=resolved,
        task_id=task_id,
        confirm_high_risk=bool(confirm_high_risk),
        lesson_candidate=lesson_candidate or None,
        no_new_lesson_reason=no_new_lesson_reason or None,
        detail="full",
    )
    if not isinstance(reply, dict) or not reply.get("ok"):
        error = reply.get("error") if isinstance(reply, dict) else "accept_reply_unreadable"
        return {
            "ok": False,
            "closed": False,
            **identity,
            "error": error,
            "status": fold["status"],
            "red": [completion_inbox.close_card_accept_refused(_CLOSE_CARD_TOOL, error)],
            "next_calls": fold["next_calls"],
        }
    closed: dict[str, Any] = {"ok": True, "closed": True, **identity, **_close_card_receipt(reply)}
    if include_receipt:
        closed["receipt"] = reply
    return closed


def _accept_in_flight_refusal(
    manager: Any, request_id: str, task_id: str
) -> dict[str, Any] | None:
    """``accept_in_progress`` for a duplicate accept, read without any lock.

    None when nothing is in flight -- and when this manager cannot answer at
    all (it has no process dir to read): the call then reaches
    ``accept_review``, whose own claim on the marker decides.
    """

    try:
        return process_launcher_accept_review.accept_in_flight(
            manager, task_id, request_id
        )
    except (AttributeError, OSError, TypeError):
        return None


def _with_accept_job(
    reply: dict[str, Any], request_id: str, task_id: str, status: Any
) -> dict[str, Any]:
    """NF-2026-02818: add the detached accept job's state under ``accept_job``.

    A read of the job directory by request/task alone (``accept_job.peek``):
    nothing is consumed or archived, and the key is absent when no job exists.
    The task comes from the status card, else from the caller's task_id.
    """
    from . import accept_job

    card = status.get("task_card") if isinstance(status, dict) else None
    latest = status.get("latest_event") if isinstance(status, dict) else None
    resolved = ""
    for source in (card, latest):
        if not resolved and isinstance(source, dict):
            resolved = str(source.get("task_id") or "")
    resolved = resolved or str(task_id or "")
    if not resolved:
        return reply
    manager = process_launcher.default_manager()
    peeked = accept_job.peek(
        core.repo_root(), request_id, resolved,
        lambda: _accept_in_flight_refusal(manager, request_id, resolved),
    )
    return reply if peeked is None else {**reply, "accept_job": peeked}


@mcp.tool()
def aiworkhub_agent_list_processes(
    limit: int = 100,
    detail: Literal["summary", "full"] = "summary",
) -> dict[str, Any]:
    """READ-ONLY: summarize latest processes; use detail='full' for legacy records.

    Use this for the newest worker processes across all tasks; use
    aiworkhub_agent_task_status for one launched request in detail.

    Args:
        limit: Number of latest processes to read, integer 1-1000; default 100, any other value is refused with invalid_limit.
        detail: summary (default) returns counts by state and terminal substatus plus newest/oldest timestamps; full returns the complete legacy process records.
    """

    if detail not in {"summary", "full"}:
        raise ValueError("invalid_detail: detail must be 'summary' or 'full'")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise ValueError("invalid_limit: limit must be an integer from 1 through 1000")

    payload = process_launcher.default_manager().list_processes(limit=limit)
    if detail == "full":
        return payload

    processes = payload.get("processes")
    rows = processes if isinstance(processes, list) else []
    state_counts: dict[str, int] = {}
    terminal_substatus_counts: dict[str, int] = {}
    timestamps: list[str] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        state = str(row.get("state") or "unknown")
        state_counts[state] = state_counts.get(state, 0) + 1
        terminal_substatus = str(row.get("terminal_substatus") or "")
        if terminal_substatus:
            terminal_substatus_counts[terminal_substatus] = (
                terminal_substatus_counts.get(terminal_substatus, 0) + 1
            )
        timestamp = str(row.get("timestamp") or "")
        if timestamp:
            timestamps.append(timestamp)

    def bounded_text(value: str) -> str | dict[str, Any]:
        encoded = value.encode("utf-8")
        if len(encoded) <= 128:
            return value
        preview = encoded[:96].decode("utf-8", errors="ignore")
        return {
            "preview": preview,
            "utf8_bytes": len(encoded),
            "sha256": hashlib.sha256(encoded).hexdigest(),
        }

    def counts_digest(counts: dict[str, int]) -> str:
        canonical = json.dumps(
            dict(sorted(counts.items())),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def bounded_counts(counts: dict[str, int], *, include_values: bool = True) -> Any:
        ordered = dict(sorted(counts.items()))
        encoded = json.dumps(ordered, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(ordered) <= 16 and len(encoded) <= 1024:
            return ordered
        shown = list(ordered.items())[:6] if include_values else []
        shown_total = sum(count for _, count in shown)
        return {
            "values": [
                {"value": bounded_text(value), "count": count}
                for value, count in shown
            ],
            "overflow": {
                "distinct_count": len(ordered) - len(shown),
                "occurrence_count": sum(ordered.values()) - shown_total,
                "all_counts_sha256": counts_digest(ordered),
            },
        }

    def timestamp_extrema(values: list[str]) -> tuple[str | None, str | None]:
        aware: list[tuple[datetime, str]] = []
        for value in values:
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError:
                continue
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                continue
            aware.append((parsed.astimezone(timezone.utc), value))

        if aware:
            # Original strings break equal-instant ties deterministically.
            newest = max(aware, key=lambda item: (item[0], item[1]))[1]
            oldest = min(aware, key=lambda item: (item[0], item[1]))[1]
            return newest, oldest
        if values:
            # Preserve deterministic legacy behavior when every value is malformed or naive.
            return max(values), min(values)
        return None, None

    scanned_count = len(rows)
    total_count = payload.get("total_requests")
    if isinstance(total_count, bool) or not isinstance(total_count, int):
        total_count = scanned_count
    newest_timestamp, oldest_timestamp = timestamp_extrema(timestamps)
    summary = {
        "ok": bool(payload.get("ok")),
        "detail": "summary",
        "requested_count": limit,
        "scanned_count": scanned_count,
        "total_count": total_count,
        "returned_count": 0,
        "truncated": scanned_count > 0 or total_count > scanned_count,
        "full_detail_available": True,
        # NF-2026-01359: the cap that admits launches stays visible in the default view.
        "concurrency_limit": payload.get("concurrency_limit"),
        "workforce_cap": payload.get("workforce_cap"),
        "state_counts": bounded_counts(state_counts),
        "terminal_substatus_counts": bounded_counts(terminal_substatus_counts),
        "timing": {
            "newest_timestamp": (
                bounded_text(newest_timestamp) if newest_timestamp is not None else None
            ),
            "oldest_timestamp": (
                bounded_text(oldest_timestamp) if oldest_timestamp is not None else None
            ),
        },
    }
    if len(json.dumps(summary, ensure_ascii=False).encode("utf-8")) > 4096:
        summary["state_counts"] = bounded_counts(state_counts, include_values=False)
        summary["terminal_substatus_counts"] = bounded_counts(
            terminal_substatus_counts,
            include_values=False,
        )
    return summary


@mcp.tool()
def aiworkhub_dispatcher_ensure_started() -> dict[str, Any]:
    """Idempotently ensure exactly one callback dispatcher is running for
    the active repository, bound to the currently-selected coordinator
    target (B857). Called by the VS Code extension after every MCP
    handshake (activation, tab-deserialization, reload) and after an
    explicit coordinator-target switch -- never starts a second thread and
    never marks an uninitialized repository as degraded."""

    return core.dispatcher_ensure_started()


@mcp.tool()
def aiworkhub_dispatcher_health() -> dict[str, Any]:
    """READ-ONLY: dispatcher running/stopped, selected coordinator target,
    repository identity, pending callback count, and last delivery/error.
    Use this when callbacks stop arriving; use aiworkhub_source_graph_health when Source Graph answers
    look stale, and for a cross-subsystem verdict run the one-call doctor check."""

    return core.dispatcher_health()


def _doctor_stale_processing_probe() -> dict[str, Any]:
    """Doctor probe: cards left ``processing`` with a dead worker (read-only)."""

    return doctor.stale_processing_result(stale_recovery.build_recovery_actions())


def _doctor_shared_store_regression(reply: dict[str, Any]) -> dict[str, Any]:
    """Doctor section: did a tracked shared store go backwards (read-only).

    ``shared_store_guard.check``'s answer: ``state`` healthy, regressed or no_sample (no
    sentinel to compare with, never reported healthy) and one row per store. A regressed
    state is also a problem of the verdict. A check that cannot run is ``no_sample`` with
    its ``error``, never healthy.
    """

    from . import shared_store_guard

    try:
        section = shared_store_guard.check(core.repo_root())
    except Exception as exc:  # the doctor reports, it never raises
        return {
            "state": shared_store_guard.STATE_NO_SAMPLE,
            "snapshot": None,
            "stores": [],
            "regressions": [],
            "error": f"{type(exc).__name__}: {exc}",
        }
    if section["state"] == shared_store_guard.STATE_REGRESSED:
        reply["verdict"] = "problem"
        reply.setdefault("problems", []).append(
            {
                "name": "shared_store_regression",
                "state": "problem",
                "summary": "; ".join(
                    shared_store_guard.describe(item) for item in section["regressions"]
                )[: doctor.SUMMARY_MAX_CHARS],
                "next_tool": "aiworkhub_doctor_diagnose",
            }
        )
    return section


@mcp.tool()
def aiworkhub_doctor_diagnose(heap_census: bool = False) -> dict[str, Any]:
    """READ-ONLY: what is wrong right now. Runs the task, dispatcher,
    source-graph, manager-route and stale-processing health probes concurrently
    and returns one verdict (ok/problem/unavailable) with the non-ok probes, the
    tool to call next and, where one exists, the repair_tool to run (never run
    by the doctor), each probe's elapsed_ms, plus server_process: this answering
    process's pid, memory and
    runtime generation. heap_census=true adds server_process.heap_census, a
    bounded live-heap census (top types, largest containers, gc counts; type
    names and sizes only) -- slower, use when hunting the server's memory.
    Use first when something fails and the cause is unknown; use aiworkhub_environment_preflight for pre-launch readiness.

    Args:
        heap_census: true adds the bounded live-heap census to server_process (slower).
    """

    reply = doctor.diagnose(
        {
            "aiworkhub_task_health": aiworkhub_task_health,
            "aiworkhub_dispatcher_health": core.dispatcher_health,
            "aiworkhub_source_graph_health": core.source_graph_health,
            "aiworkhub_manager_route_health": manager_lane.route_health,
            doctor.STALE_PROCESSING_PROBE: _doctor_stale_processing_probe,
        },
        heap_census=heap_census,
    )
    if "server_process" not in reply:
        reply["server_process"] = doctor.server_process()
    reply["shared_store_regression"] = _doctor_shared_store_regression(reply)
    return reply


@mcp.tool()
def aiworkhub_manager_callback_lane_claim() -> dict[str, Any]:
    """MANAGER WRITE: take the callback lane back for this verified manager.

    Selects the caller's own verified provider and session in the repository's
    coordinator-target file (atomic replace, unrelated keys kept), so callbacks
    and ``aiworkhub_task_create`` route to this manager again. Refuses with a stable reason,
    leaving the file unchanged, when the caller has no verified route, is Codex
    without a live route, or another live Manager Chat or Codex route holds the
    lane. Every claim and refusal appends one audit row."""

    if not core.writes_allowed():
        return {"ok": False, "error": "write_gate_closed"}
    return manager_lane.claim_callback_lane()


@mcp.tool()
def aiworkhub_dispatcher_stop() -> dict[str, Any]:
    """Stop and unregister the active repository's callback dispatcher, if
    any. Called on workspace/repository switch and extension deactivation
    so no cross-repository read or delivery can happen afterward."""

    return core.dispatcher_stop()


@mcp.tool()
def aiworkhub_dispatcher_watchdog() -> dict[str, Any]:
    """Detect and auto-recover a down-but-expected callback dispatcher.

    Intended for the VS Code extension's periodic refresh: when dispatch is
    expected for this process (extension-owned coordinator or verified Claude
    manager) but the dispatcher is unregistered/stopped, lost its repo_id, or
    reports a start error, this re-ensures it in place. A healthy dispatcher, a
    manager-inbox session, or a process where dispatch is not expected is left
    untouched. Accumulated durable-outbox callbacks replay automatically once
    the dispatcher is back."""

    return core.dispatcher_watchdog()


# ---------------------------------------------------------------------------
# 0.6.30: Source Graph automatic indexing lifecycle. Repo-bound (one daemon
# per canonical repository, no global cross-repo DB, no legacy AITools).
# Called by the VS Code extension after every MCP handshake (activation,
# tab-deserialization, reload) and before child termination/repo switch --
# same convention as the dispatcher tools above.
# ---------------------------------------------------------------------------


@mcp.tool()
def aiworkhub_source_graph_ensure_started() -> dict[str, Any]:
    """Idempotently ensure exactly one Source Graph indexing daemon is
    running for the active repository. Safe to call repeatedly (InitRepo,
    activation, tab-deserialization, reload) -- never starts a second
    thread and never fabricates a running daemon for an uninitialized
    repository."""

    return core.source_graph_ensure_started()


def _source_graph_detail_reply(result: Any, tool: str, detail: str) -> Any:
    """Render a Source Graph health-shaped payload for ``detail``.

    Only ``summary`` folds; ``evidence``/``full`` and a non-dict payload pass
    through unchanged, so in-process callers of core keep the raw dict.
    """

    if detail != "summary" or not isinstance(result, dict):
        return result
    folded = mcp_summary_folds.fold_source_graph_health_summary(result)
    folded["detail"] = detail
    folded["detail_request"] = {"full": {"tool": tool, "detail": "full"}}
    return folded


@mcp.tool()
def aiworkhub_source_graph_health(detail: StatusDetail = "summary") -> dict[str, Any]:
    """READ-ONLY: Source Graph indexing daemon health for the active
    repository -- indexing/ready/degraded status, last report/error/time.
    Use this when Source Graph answers look stale or fail; use aiworkhub_dispatcher_health when callbacks
    stop arriving, and for a cross-subsystem verdict run the one-call doctor check.

    ``detail="summary"`` (default) keeps every top-level scalar exact and folds
    each top-level dict/list to ``{summarized, bytes, sha256}`` plus its own
    status/state/degraded/ok and ``degraded_reasons``; ``detail="full"``
    (``"evidence"`` behaves the same) returns the daemon payload unchanged.

    Args:
        detail: summary (default) folds nested blocks to identity plus their status facts; evidence and full both return the complete health payload.
    """

    refusal = _detail_refusal(detail)
    if refusal is not None:
        return refusal
    return _source_graph_detail_reply(core.source_graph_health(), "aiworkhub_source_graph_health", detail)


@mcp.tool()
def aiworkhub_source_graph_refresh_now(detail: StatusDetail = "summary") -> dict[str, Any]:
    """Force one bounded incremental (or first-ever full) Source Graph
    build now, non-overlapping with the periodic background refresh.

    The reply is the daemon health payload: ``detail="summary"`` (default)
    folds it exactly like ``aiworkhub_source_graph_health``; ``detail="full"``
    (``"evidence"`` behaves the same) returns it unchanged. An unknown
    ``detail`` is refused before any refresh is requested.

    Args:
        detail: summary (default) folds nested blocks to identity plus their status facts; evidence and full both return the complete payload.
    """

    refusal = _detail_refusal(detail)
    if refusal is not None:
        return refusal
    return _source_graph_detail_reply(
        core.source_graph_refresh_now(), "aiworkhub_source_graph_refresh_now", detail
    )


@mcp.tool()
def aiworkhub_source_graph_stop() -> dict[str, Any]:
    """Stop and unregister the active repository's Source Graph indexing
    daemon, if any. Called on workspace/repository switch and extension
    deactivation so no cross-repository indexing thread survives."""

    return core.source_graph_stop()


@mcp.tool()
def aiworkhub_manager_callback_wait(
    timeout_seconds: int = 240, ack_batch_id: str = "", ack_lease_id: str = ""
) -> dict[str, Any]:
    """BLOCKING READ/CLAIM: wait for a callback for this process's verified
    manager mailbox route (a Claude Code or OpenCode session; the provider is
    resolved from the verified route, never from an argument).  The loop is
    this one repeated call: pass the previous reply's ``batch_id``/``lease_id``
    as ``ack_batch_id``/``ack_lease_id``, or call ``aiworkhub_manager_callback_ack``;
    an unacknowledged lease is retried, never lost.  Use it after the watcher
    from ``aiworkhub_manager_bootstrap``'s ``mailbox.watch_argv`` exits.

    Args:
        timeout_seconds: Seconds to wait for a callback; default 240, clamped to a server maximum (at least 1) that the reply reports.
        ack_batch_id: batch_id from the previous callback_ready reply, acknowledged while the next batch is claimed; leave empty on the first wait.
        ack_lease_id: lease_id from that same callback_ready reply; pass it together with ack_batch_id.
    """

    # NF-2026-02499: the reply is assembled by the route's own wait; pending
    # provider quota events are claimed exactly once after it succeeds and ride
    # it as ``quota_events`` (callback_store.callback_wait_with_quota_events).
    # NF-2026-02496: infra-blocked cards a live fix clears ride it as ``retry_now``.
    return _with_infra_retry_now(core.callback_store.callback_wait_with_quota_events(
        core.manager_mailbox.manager_callback_wait,
        core._canonical_connect,
        timeout_seconds,
        ack_batch_id,
        ack_lease_id,
    ))


@mcp.tool()
def aiworkhub_manager_callback_ack(batch_id: str, lease_id: str) -> dict[str, Any]:
    """WRITE: acknowledge one exact callback batch returned to this same
    verified manager mailbox route by ``aiworkhub_manager_callback_wait``.

    Args:
        batch_id: batch_id of the callback_ready reply being acknowledged.
        lease_id: lease_id from that same callback_ready reply.
    """

    return core.manager_mailbox.manager_callback_ack(batch_id, lease_id)


@mcp.tool()
def aiworkhub_claude_callback_wait(
    timeout_seconds: int = 240, ack_batch_id: str = "", ack_lease_id: str = ""
) -> dict[str, Any]:
    """BLOCKING READ/CLAIM: wait for a callback for this verified Claude
    Code manager session.  Alias of ``aiworkhub_manager_callback_wait`` on a
    Claude route.  Acknowledge the previous batch by passing its
    ``batch_id``/``lease_id`` as ``ack_batch_id``/``ack_lease_id`` here, or
    call ``aiworkhub_claude_callback_ack``; an unacknowledged lease is
    retried, never lost.

    Args:
        timeout_seconds: Seconds to wait for a callback; default 240, clamped to a server maximum (at least 1) that the reply reports.
        ack_batch_id: batch_id from the previous callback_ready reply, acknowledged while the next batch is claimed; leave empty on the first wait.
        ack_lease_id: lease_id from that same callback_ready reply; pass it together with ack_batch_id.
    """

    # NF-2026-02499: pending provider quota events ride the reply as ``quota_events``.
    # NF-2026-02496: infra-blocked cards a live fix clears ride it as ``retry_now``.
    return _with_infra_retry_now(core.callback_store.callback_wait_with_quota_events(
        core.claude_callback_wait,
        core._canonical_connect,
        timeout_seconds,
        ack_batch_id,
        ack_lease_id,
    ))


@mcp.tool()
def aiworkhub_claude_callback_ack(batch_id: str, lease_id: str) -> dict[str, Any]:
    """WRITE: acknowledge one exact callback batch returned to this same
    verified Claude manager session.  Alias of ``aiworkhub_manager_callback_ack``.

    Args:
        batch_id: batch_id of the callback_ready reply being acknowledged.
        lease_id: lease_id from that same callback_ready reply.
    """

    return core.claude_callback_ack(batch_id, lease_id)


# ---------------------------------------------------------------------------
# 0.6.30: Quality Evidence Engine -- read-only detection/profile/evidence
# tools plus one bounded run tool that only ever executes repo-declared
# argv-array commands (shell=False). Never installs tools; absence of an
# optional gate reports not_available, never a silent pass.
# ---------------------------------------------------------------------------


@mcp.tool()
def aiworkhub_quality_profile() -> dict[str, Any]:
    """READ-ONLY: zero-config detected languages/declared/installed tools.
    Use before aiworkhub_quality_run_checks to see what the repo declares; it runs nothing. Use aiworkhub_suite_profile to time one check."""

    return quality_evidence.build_zero_config_profile(core.repo_root())


@mcp.tool()
def aiworkhub_known_bug_scan(
    changed_paths: list[str],
    output_format: Literal["native", "sarif"] = "native",
) -> dict[str, Any]:
    """READ-ONLY: scan bounded changed paths for known bug patterns.

    Native and SARIF outputs preserve the same truth boundary: a static
    candidate is not reported as runtime-reproduced evidence.

    Args:
        changed_paths: Repository-relative paths of the changed files to scan, duplicates ignored; files skipped for size are listed under skipped_paths rather than counted clean.
        output_format: native (default) returns the scanner report; sarif returns the same findings as a SARIF document.
    """

    report = known_bug_scanner.scan_changed_paths(core.repo_root(), changed_paths)
    return known_bug_scanner.to_sarif(report) if output_format == "sarif" else report


@mcp.tool()
def aiworkhub_eval_artifact_gate(
    changed_paths: list[str] | None = None,
) -> dict[str, Any]:
    """READ-ONLY: recompute registered eval verdicts from retained rows.

    A PASS over zero eligible rows or a summary/count/aggregate divergence is
    returned as blocking evidence. The tool never rewrites an artifact.

    Args:
        changed_paths: Repository-relative paths changed by the task; only registered eval artifacts whose summary or rows file is listed are evaluated, the rest report not_applicable. Omit to evaluate every registered artifact.
    """

    return quality_evidence.eval_artifact_gate.evaluate(
        core.repo_root(), changed_paths=changed_paths
    )


@mcp.tool()
def aiworkhub_contract_consistency_check() -> dict[str, Any]:
    """READ-ONLY: detect managed provider/worker instruction drift."""

    return evidence_instruments.contract_consistency_check(core.repo_root())


@mcp.tool()
def aiworkhub_source_graph_retrieval_eval() -> dict[str, Any]:
    """READ-ONLY: run registered precision@k/MRR cases through manager MCP wrapper.

    Threads a real, repository-bound
    ``external_qualification.canonical_acceptance_authority`` per declared
    case attempt, so ``accepted_outcome_coverage`` is measured from canonical
    task evidence instead of staying permanently pending.
    """

    repo_root = core.repo_root()

    def _acceptance_authority_factory(task_id: str, request_id: str):
        try:
            card = task_store.get_task(repo_root, task_id)
        except (task_store.TaskStoreError, OSError, ValueError, TypeError):
            return None
        if not isinstance(card, dict):
            return None
        try:
            authority = external_qualification.canonical_acceptance_authority(
                repo_root, card, task_id=task_id, request_id=request_id,
            )
        except ValueError:
            return None
        authority.current_card = card
        return authority

    return evidence_instruments.source_graph_retrieval_eval(
        repo_root,
        query_fn=lambda **kwargs: manager_ai_tools.source_graph_query(
            **kwargs, compact_replay=False,
        ),
        acceptance_authority_factory=_acceptance_authority_factory,
    )


@mcp.tool()
def aiworkhub_session_token_profile(task_id: str | None = None) -> dict[str, Any]:
    """READ-ONLY: observed provider tokens plus separately-labelled prompt bytes.
    Use to see where one session's input tokens went; use aiworkhub_task_cost_ledger for per-task cost instead.

    Args:
        task_id: Optional task id to restrict the profile to that task's usage records and prompt-budget events; omit to profile every task.
    """

    return evidence_instruments.session_token_profile(core.repo_root(), task_id=task_id)


@mcp.tool()
def aiworkhub_risk_mode_precision_bench() -> dict[str, Any]:
    """READ-ONLY: per-mode/language precision from adjudicated registered rows."""

    return evidence_instruments.risk_mode_precision_bench(core.repo_root())


@mcp.tool()
def aiworkhub_quality_gate_ratchet(
    violations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """READ-ONLY: report new quality identities and no-net-growth overflow.

    Args:
        violations: Currently observed violations, each an object with an id string; ids missing from the .aiworkhub/quality-ratchet.json baseline are reported as new. Omit to pass none.
    """

    return evidence_instruments.quality_gate_ratchet(
        core.repo_root(), violations=violations or []
    )


@mcp.tool()
def aiworkhub_prompt_bundle_ab_report() -> dict[str, Any]:
    """READ-ONLY: evaluate preregistered matched A/B provider-usage rows."""

    return evidence_instruments.prompt_bundle_ab_report(core.repo_root())


@mcp.tool()
def aiworkhub_suite_profile(
    check_id: str,
    repeats: int = 2,
) -> dict[str, Any]:
    """Execute one repo-declared quality check repeatedly; shell is never used.
    Use to measure the runtime spread or flakiness of one declared check; use aiworkhub_quality_run_checks for one pass over all checks.

    Args:
        check_id: Id of a check declared in the repository's .aiworkhub/quality.json; an unknown id returns declared_check_not_found.
        repeats: How many times to run the check; default 2, clamped to 1-5.
    """

    descriptors = quality_evidence.declared_check_descriptors(core.repo_root())
    selected = next((row for row in descriptors if row.check_id == check_id), None)
    if selected is None:
        return {"ok": False, "error": "declared_check_not_found", "check_id": check_id}
    argv = [sys.executable if part == "{python}" else part for part in selected.command]
    return evidence_instruments.suite_profile(
        core.repo_root(), argv=argv, repeats=repeats
    )


@mcp.tool()
def aiworkhub_runtime_coverage_preview(artifact_path: str) -> dict[str, Any]:
    """READ-ONLY: parse a repo-local coverage.py JSON artifact.

    Args:
        artifact_path: Repository-relative path of a coverage.py JSON report (coverage json output); a path outside the repository or a file that is not a regular file is refused.
    """

    try:
        return evidence_instruments.coverage_import_preview(
            core.repo_root(), artifact_path=artifact_path
        )
    except evidence_instruments.EvidenceInstrumentError as exc:
        return {"ok": False, "error": str(exc)[:240]}


@mcp.tool()
def aiworkhub_runtime_coverage_import(artifact_path: str) -> dict[str, Any]:
    """WRITE-GATED: atomically project repo-local coverage into Source Graph.

    Args:
        artifact_path: Repository-relative path of a coverage.py JSON report (coverage json output); a path outside the repository or a file that is not a regular file is refused.
    """

    if not core.writes_allowed():
        return {"ok": False, "error": "write_gate_closed"}
    try:
        return evidence_instruments.coverage_import_apply(
            core.repo_root(), artifact_path=artifact_path
        )
    except evidence_instruments.EvidenceInstrumentError as exc:
        return {"ok": False, "error": str(exc)[:240]}


@mcp.tool()
def aiworkhub_quality_run_checks(changed_paths: list[str] | None = None) -> dict[str, Any]:
    """Run repo-declared .aiworkhub/quality.json build/test/lint/typecheck
    commands (argv arrays only, shell=False). Fails closed on malformed
    config. Diff/new-code-first: pass ``changed_paths`` to scope evidence.
    Use to gate a change on the declared checks; read the declared profile first if unsure what is declared.

    Args:
        changed_paths: Repository-relative paths changed by the task; scopes which declared checks apply and is recorded as each check's affected_paths. Omit to run the checks unscoped.
    """

    root = core.repo_root()
    try:
        config_status = quality_evidence.repo_config_status(root)
        if config_status["status"] != "configured":
            return {
                "ok": False,
                "status": "unverified",
                "error": config_status["reason"],
                "schema_id": quality_evidence.SCHEMA_ID,
                "checks": [],
                "repository_quality_policy": config_status,
            }
        checks = quality_evidence.run_declared_checks(root, changed_paths=changed_paths)
    except quality_evidence.MalformedConfigError as exc:
        return {"ok": False, "error": str(exc), "schema_id": quality_evidence.SCHEMA_ID}
    return {
        "ok": True,
        "status": "verified" if all(c.status == quality_evidence.STATUS_PASSED for c in checks) else "unverified",
        "schema_id": quality_evidence.SCHEMA_ID,
        "checks": [c.to_dict() for c in checks],
        "repository_quality_policy": config_status,
    }


@mcp.tool()
def aiworkhub_quality_evidence_packet(changed_paths: list[str] | None = None) -> dict[str, Any]:
    """READ-ONLY: full canonical evidence packet -- profile, declared
    checks, risk-based optional-gate policy metadata (not_available !=
    passed), and the cross-provider read-only quality_reviewer contract.

    Args:
        changed_paths: Repository-relative paths changed by the task, recorded as affected_paths on each declared check; omit to leave the checks unscoped.
    """

    return quality_evidence.build_evidence_packet(core.repo_root(), changed_paths=changed_paths)


@mcp.tool()
def aiworkhub_quality_calibration_report() -> dict[str, Any]:
    """READ-ONLY: run the deterministic positive/negative gate matrix."""

    return quality_calibration.run_calibration()


@mcp.tool()
def aiworkhub_environment_preflight(
    adapter_id: str | None = None, detail: StatusDetail = "summary"
) -> dict[str, Any]:
    """READ-ONLY: unified repository/policy/Source Graph/provider readiness.
    Use before launching workers to confirm readiness; use aiworkhub_doctor_diagnose when something is already failing.

    Provider access is reported as observed only when an adapter-specific
    bridge or credential readiness source proves it; installed CLI binaries
    alone remain ``installed_unverified_access``.

    ``detail="summary"`` (default) folds Source Graph's refresh-job report to
    identity plus state, ``providers`` to a flat ``{adapter_id: status}``
    map, ``provider_route_contracts.route_families`` to one
    ``{family, status, count}`` row each, ``policy`` to its verdict fields,
    ``worker_finalization`` to its state fields, and each of
    ``provider_summary``'s route/capability lists and its
    ``route_status_questions`` block to a count plus a short id preview (or
    identity); with ``adapter_id`` given, ``providers`` and
    ``provider_observability.adapters``/``providers`` are filtered to that
    adapter. ``detail="evidence"`` behaves like ``"full"``: both return
    ``repo_policy.build_preflight`` exactly.

    Args:
        adapter_id: Optional provider adapter id to check and to narrow the provider report to; an unsupported id adds selected_adapter_unsupported to errors. Omit to report every adapter.
        detail: summary (default) folds the report to counts and short previews; evidence and full both return the complete report.
    """

    refusal = _detail_refusal(detail)
    if refusal is not None:
        return refusal
    report = repo_policy.build_preflight(core.repo_root(), adapter_id=adapter_id)
    if detail != "summary":
        return report
    folded = mcp_summary_folds.fold_preflight_summary(report, adapter_id=adapter_id)
    folded["detail"] = detail
    folded["detail_request"] = {
        "full": {
            "tool": "aiworkhub_environment_preflight",
            "adapter_id": adapter_id,
            "detail": "full",
        },
    }
    return folded


@mcp.tool()
def aiworkhub_storage_recover_stranded_worktrees(
    confirm: bool = False, reason: str = ""
) -> dict[str, Any]:
    """Recover retained worktrees stranded outside every reclamation path.

    NF-2026-00279: the storage observability surface recommends this recovery,
    but it had no tool/MCP/CLI entry point, so an operator was told to run
    something they could not. This exposes it as a real action.

    READ-ONLY first: ``confirm=False`` (the default) returns a report of the
    worktrees that would be re-registered and those that are orphaned-but-
    reclaimable, mutating nothing. ``confirm=True`` requires a non-empty
    ``reason``, reinstates the provably-owned registrations, and records the
    reason in the audit log.

    Args:
        confirm: false (default) only reports what would be recovered and changes nothing; true performs the recovery and requires a non-empty reason.
        reason: Why the recovery is being run; required and non-empty when confirm is true, recorded in the audit log. Leave empty for the report.
    """

    from . import storage_retention

    return storage_retention.recover_stranded_worktrees(
        core.repo_root(), confirm=confirm, reason=reason
    )


# NF-2026-02053: the startup sweep imported storage_retention and walked the
# repository while the client was still waiting for initialize/tools/list, and
# that work held the GIL the stdio reader needs. Startup now waits for the
# first tools/list response (set by the stdlib transport) and, for transports
# that never report it, for a bounded delay; shutdown cancels a pending wait.
_FIRST_TOOLS_LIST_SERVED = threading.Event()
_STARTUP_SWEEP_CANCELLED = threading.Event()
_STARTUP_SWEEP_MAX_DELAY_SECONDS = 60.0
_STARTUP_SWEEP_JOIN_SECONDS = 2.0


def _mark_first_tools_list_served() -> None:
    _FIRST_TOOLS_LIST_SERVED.set()


def _enforce_terminal_retention_safely(root: Path) -> None:
    """Schedule retention without racing another MCP process's cleanup lane.

    Never before the first tools/list has been answered (or the bounded
    startup delay has elapsed), and never once shutdown has begun.
    """

    _FIRST_TOOLS_LIST_SERVED.wait(timeout=_STARTUP_SWEEP_MAX_DELAY_SECONDS)
    if _STARTUP_SWEEP_CANCELLED.is_set():
        return
    try:
        from . import storage_retention

        # Every editor/client owns a separate stdio MCP process. Running terminal
        # retention directly here let all of them move the same backlog at once.
        # The repository cleanup scheduler uses the cross-process platform lock
        # and now includes terminal logs, so startup joins that single authority.
        storage_retention.schedule_repository_cleanup(root)
    except Exception:
        # Retention remains observable through its preview/audit surfaces and
        # can be retried on the next startup.  A cleanup failure must never
        # make the task-control MCP unavailable.
        return


def _ensure_hub_mail_listener_safely() -> None:
    """Start the WorkHub Mail listener the owner enabled; never fail MCP startup.

    ``ensure_listener`` acts only on a persisted enabled=true config and the
    pidfile keeps one listener per home, so every MCP process may call it.
    """

    try:
        hub_mail_net.ensure_listener()
    except Exception as exc:  # noqa: BLE001 - autostart is best effort, MCP must stay up
        print(
            f"aiworkhub: hub mail listener autostart failed: {type(exc).__name__}: {str(exc)[:200]}",
            file=sys.stderr,
            flush=True,
        )


def _start_exchange_sync_safely(root: Path, holder: list) -> None:
    """Start the Exchange auto-sync thread (NF-2026-02938) off the stdio thread.

    The import pulls in the whole Exchange client (ctypes, http.client,
    urllib.request) and holds the GIL the stdio reader needs, so like the
    retention sweep (NF-2026-02053) it waits for the first tools/list reply or
    the bounded startup delay. Exchange is additive: a runner that cannot start
    must not take MCP down.
    """
    _FIRST_TOOLS_LIST_SERVED.wait(timeout=_STARTUP_SWEEP_MAX_DELAY_SECONDS)
    if _STARTUP_SWEEP_CANCELLED.is_set():
        return
    try:
        from . import exchange_sync

        holder.append(exchange_sync.start(root))
    except Exception:
        pass


def _start_task_reconciler_safely(root: Path) -> None:
    """Start the task reconciler without ever making MCP unavailable.

    Runs on a daemon thread: reconciliation walks the task store and the
    retained workspaces, which is measured in tens of seconds on a large
    repository, and blocking the stdio thread for that long makes `initialize`
    miss the client's request deadline.  Failure stays diagnosable through the
    reconciler's own health surface and the next reload retries registration.
    """
    # Every MCP client gets its own server process, but only a write-enabled
    # manager process can drive the reconciler's task/reviewer transitions.
    # A read-only dashboard child must not take the repository-wide owner lock
    # and then fail every system-owned review action at the write gate.
    if not core.writes_allowed():
        return
    try:  # NF-2026-02859: before the reconciler settles a lost worker as worker_failed.
        from . import restart_recovery

        problems = restart_recovery.mark_lost_workers(root).get("errors")
    except Exception as exc:  # noqa: BLE001 -- MCP must stay available
        problems = [f"{type(exc).__name__}:{exc}"[:240]]
    if problems:
        print(
            f"aiworkhub: lost worker marking failed: {json.dumps(problems)[:2000]}",
            file=sys.stderr,
            flush=True,
        )
    try:
        task_reconciler.ensure_started(root)
    except Exception as exc:  # noqa: BLE001 -- MCP must stay available
        # The reconciler is the only thing that finalizes an exited worker.
        # Swallowing this silently was indistinguishable from success: cards
        # sat in `processing` while every health surface answered "fine".
        # MCP still starts, but the failure is now on the record it reads.
        task_reconciler.write_status(root, {
            "pid": os.getpid(),
            "repo": str(root),
            "startup_error": f"{type(exc).__name__}:{exc}"[:500],
            "scan_finished_epoch": None,
        })


def _reconcile_host_jobs_safely(root: Path) -> None:
    """Resume host jobs a crash or power cut left without a runner; never fail MCP.

    Only a write-enabled manager process may spawn job children, so a read-only
    dashboard child leaves lost jobs alone (they still read as ``lost``).
    """

    if not core.writes_allowed():
        return
    try:
        from . import host_job

        outcomes = host_job.reconcile_after_restart(root)["jobs"]
        problems = [item for item in outcomes if item["outcome"] == "error"]
    except Exception as exc:  # noqa: BLE001 - MCP must stay up; the failure is logged
        problems = [{"outcome": "error", "reason": f"{type(exc).__name__}:{exc}"[:240]}]
    if problems:
        print(
            f"aiworkhub: host job reconcile failed: {json.dumps(problems)[:2000]}",
            file=sys.stderr,
            flush=True,
        )


def _detach_inheritable_stdin() -> None:
    """Keep the JSON-RPC request pipe out of every child process.

    NF-2026-00015, measured on Windows inside this exact server process: a child
    that inherits this server's stdin handle hangs BEFORE it executes its own
    first statement. ``git --version``, which opens no repository, timed out at
    15 s, and so did a bare ``python -c`` whose only job was to append a marker
    file -- the marker was never written. The identical commands with a detached
    stdin returned in 0.03 s and 0.10 s. Every coordinator child that does not
    redirect stdin is therefore affected: ``git ls-files -z`` burned its entire
    120 s budget inside ``toolchain_authority.repository_tracked_paths`` and
    ``aiworkhub_task_create`` looked like it had stalled, while the create path
    itself answers in 0.16 s. Linux does not share the behaviour, which is why
    the same code is healthy there.

    Rebinding descriptor 0 to the null device also removes a correctness hazard
    that exists on EVERY platform: a child holding the request pipe can consume
    JSON-RPC bytes addressed to this server. The reader keeps a private
    duplicate, which PEP 446 makes non-inheritable, so the protocol stream
    itself is untouched. Failing to detach is never fatal -- the server keeps
    the original stdin and stays serviceable.
    """

    import io

    from . import platform_io

    try:
        private = os.dup(0)
    except OSError:
        return
    try:
        null_fd = os.open(os.devnull, os.O_RDONLY)
    except OSError:
        os.close(private)
        return
    try:
        os.dup2(null_fd, 0)
    except OSError:
        os.close(private)
        return
    finally:
        os.close(null_fd)
    # The C runtime owns descriptor 0; a child is handed the PROCESS std handle.
    # Only Windows can hold two different answers, and platform_io owns that.
    platform_io.republish_standard_input_handle()
    try:
        reader = io.TextIOWrapper(
            io.BufferedReader(io.FileIO(private, mode="rb", closefd=True)),
            encoding="utf-8",
            errors="replace",
            newline="",
        )
    except (OSError, ValueError):
        os.close(private)
        return
    sys.stdin = reader


def main() -> None:
    # NF-2026-02407: cap glibc arenas first, on BOTH backends, before any
    # thread allocates (glibc latches the limit once arena_test arenas exist).
    # The stdlib transport's own call then returns the cached outcome.
    platform_io.start_serving_heap_policy(_MCP_BACKEND_NAME)
    # Before ANY store initialization, reconciler thread or repository probe:
    # each of those spawns children, and a child that inherits the request pipe
    # is exactly what stalls this server on Windows.
    _detach_inheritable_stdin()
    # NF-2026-02496: importing infra_blocked launches no process (read-only
    # tools import it), so capture HERE, once, the commit this dev-checkout
    # process serves before any commit can land (retry_now must not call a fix
    # "live" that this process never loaded).
    from . import infra_blocked as _infra_blocked

    _infra_blocked.capture_serving_head()
    root = core.repo_root()
    # NF-2026-01780: the one registration point -- mark_done's accept hook
    # launches dependency-ready children through this server's real launcher.
    dependency_autolaunch.register_launcher(_dependency_autolaunch_launch)
    # NF-2026-02916: a served process can be killed by its client mid-launch, so
    # its reservations get the detached owner (in-process tool calls never do).
    from . import launch_job as _launch_job

    _launch_job.enable()
    # NF-2026-01783: start the WorkHub Mail listener the owner enabled (a manual
    # start persists the opt-in, stop clears it) off the stdio thread, once.
    threading.Thread(
        target=_ensure_hub_mail_listener_safely,
        name="aiworkhub-hub-mail-listener-autostart",
        daemon=True,
    ).start()
    # Additive schema migration for repositories created before NeedFix was
    # introduced. This runs before any read-only dashboard/list call so those
    # surfaces remain truthful and do not need hidden write side effects.
    try:
        task_store.ensure_needfix_storage(root)
    except Exception:
        # Keep MCP diagnostics alive if the auxiliary store cannot be opened;
        # the bounded NeedFix APIs will then return the concrete store error.
        pass
    try:
        roadmap_store.initialize_repository(root)
    except Exception:
        # Roadmap is additive; keep diagnostics/NeedFix/task control alive and
        # let the bounded Roadmap tools report the concrete storage failure.
        pass
    # The two coding-foundation stores had an initializer and no caller: nothing
    # in any bootstrap path called ``skill_registry_store.initialize_repository``
    # or ``tool_recipes_store.initialize_repository``, so neither database
    # existed until something happened to write to it. A dashboard read then
    # could not distinguish "this repository has registered nothing" from "this
    # repository was never provisioned for skills/recipes at all". Both
    # initializers are additive, idempotent and schema-only -- the same shape
    # and the same startup site as the Roadmap call directly above.
    for _foundation_store in (skill_registry_store, tool_recipes_store):
        try:
            _foundation_store.initialize_repository(root)
        except Exception:
            # Schema provisioning is additive; a store that cannot be opened
            # must not take MCP down. Its own bounded tools report the concrete
            # failure when they are called.
            pass
    # Every independently launched manager MCP child owns its repository's
    # in-process Source Graph daemon.  Dashboard activation already calls the
    # public ensure tool, but Codex/Claude/Copilot may start this stdio server
    # without opening the dashboard.  Bootstrap the idempotent daemon here so
    # a fresh/reloaded chat never observes a permanently empty/stopped graph.
    # Uninitialized repositories remain a harmless no-op.
    try:
        core.source_graph_ensure_started()
    except Exception:
        # MCP must remain available so health/InitRepo can explain or repair
        # indexing; startup indexing failure must not kill the whole server.
        pass
    # Retention is repository policy, not a dashboard-only manual action.
    # Run it off the MCP stdio thread so startup remains responsive, and only
    # after the first tools/list was answered (NF-2026-02053).
    retention_thread = threading.Thread(
        target=_enforce_terminal_retention_safely,
        args=(root,),
        name=f"aiworkhub-log-retention-{abs(hash(str(root))) & 0xffff:x}",
        daemon=True,
    )
    retention_thread.start()
    # Reconciliation scans every task row and every retained workspace, so on a
    # large repository it takes tens of seconds.  Run it off the MCP stdio thread
    # for the same reason retention is: a synchronous call here delays the reply
    # to `initialize`, and a client whose request deadline is shorter than the
    # scan reports mcp_initialize_failed:mcp_request_timeout against a server
    # that is perfectly healthy.
    threading.Thread(
        target=_start_task_reconciler_safely,
        args=(root,),
        name=f"aiworkhub-task-reconciler-{abs(hash(str(root))) & 0xffff:x}",
        daemon=True,
    ).start()
    # NF-2026-02832: a crash or power cut leaves host jobs with a dead runner and
    # nothing else restarts them. Off the stdio thread for the same reason as the
    # reconciler above: it reads every job record and may spawn children, and
    # `initialize` must not wait for that.
    threading.Thread(
        target=_reconcile_host_jobs_safely,
        args=(root,),
        name=f"aiworkhub-host-job-reconcile-{abs(hash(str(root))) & 0xffff:x}",
        daemon=True,
    ).start()
    # NF-2026-02938: a configured Exchange client says hello and pulls on its own --
    # now, when client.json changes and every 10 minutes -- so the LAN server sees this
    # hub without a manual tool call. The import and the start both run on a daemon
    # thread, never the stdio thread, so `initialize` does not wait for them; off
    # (no client.json, empty url) it opens no socket. Both backends enter here.
    exchange_sync_runners: list = []
    threading.Thread(
        target=_start_exchange_sync_safely,
        args=(root, exchange_sync_runners),
        name=f"aiworkhub-exchange-sync-start-{abs(hash(str(root))) & 0xffff:x}",
        daemon=True,
    ).start()
    try:
        mcp.run()
    finally:
        # A still-pending startup sweep is cancelled, never awaited: the gate
        # thread only schedules (the sweep itself is a daemon), so this join
        # is bounded and shutdown never waits on repository cleanup.
        _STARTUP_SWEEP_CANCELLED.set()
        _FIRST_TOOLS_LIST_SERVED.set()
        retention_thread.join(timeout=_STARTUP_SWEEP_JOIN_SECONDS)
        for runner in exchange_sync_runners:
            runner.stop()
        task_reconciler.stop_reconciler(root)


# --- NeedFix MCP manager tools (additive; bounded, repo-scoped) ---

_NEEDFIX_LIST_KEYS = (
    "id",
    "title",
    "status",
    "severity",
    "kind",
    "converted_task_id",
    "updated_at",
)


@mcp.tool(name="aiworkhub_needfix_list")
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
    full: bool = False,
    count_only: bool = False,
    breakdown: bool = False,
) -> list[dict] | int | dict:
    """List repo-scoped NeedFix entries (bounded); rows are a compact projection.

    Measured: 379 rows were 452 KB, about 1.2 KB each (NF-2026-01722, NF-2026-01726). By default each row keeps only id, title, status, severity, kind, converted_task_id and updated_at; ``full=true`` or aiworkhub_needfix_show returns the full row, which on the derived listing also carries work_state and linked_card_id/linked_card_status.

    count_only=true returns the count of the same status/kind/severity selection instead of rows; breakdown=true splits it by work state and status.

    Args:
        status: Only rows with exactly this status, e.g. captured, accepted or archived. Any status, kind or severity filter returns raw rows; omit all three for the derived active listing.
        kind: Only rows of exactly this kind, e.g. bug or improvement; omit for all kinds. Any filter returns raw rows.
        severity: Only rows of exactly this severity: critical, high, medium, low or info; omit for all. Any filter returns raw rows.
        include_archived: Also list archived rows; default false. Refused with count_only (use status=archived).
        limit: Maximum rows to return; default 100, clamped to 1-500.
        offset: Rows to skip before the first one returned, for paging; default 0.
        order_by: Sort column, created_at (default) or updated_at; any other value falls back to created_at.
        order_dir: Sort direction, DESC (default, newest first) or ASC; any other value falls back to DESC.
        query: Case-insensitive substring of the id or title, applied before limit/offset; empty (default) lists everything. Refused with count_only.
        full: Return the raw stored rows instead of the compact projection; default false.
        count_only: Return the count of the status/kind/severity selection instead of rows; default false.
        breakdown: With count_only, return {count, by_work_state, by_status} instead of the bare number; default false, refused without count_only.
    """
    if count_only:
        unsupported = [
            name for name, used in (("include_archived", include_archived), ("query", bool(query.strip())))
            if used
        ]
        if unsupported:
            return {"ok": False, "error": "count_only_filter_unsupported", "unsupported": unsupported}
        return core.needfix_count(status=status, kind=kind, severity=severity, breakdown=bool(breakdown))
    if breakdown:
        return {"ok": False, "error": "breakdown_requires_count_only"}
    listing = core.needfix_list(
        status=status,
        kind=kind,
        severity=severity,
        include_archived=include_archived,
        limit=limit,
        offset=offset,
        order_by=order_by,
        order_dir=order_dir,
        query=query,
    )
    if full:
        return listing
    return core.NeedfixListing(
        [{key: row[key] for key in _NEEDFIX_LIST_KEYS if key in row} for row in listing],
        derived=listing.derived,
        underived_reason=listing.underived_reason,
    )


@mcp.tool(name="aiworkhub_needfix_show")
def needfix_show(needfix_id: str = "", full: bool = False, needfix_ids: list[str] | None = None) -> dict:
    """Show one NeedFix by id, or up to 25 in one call; a body over 1 KB folds to its own identity.

    Use this for the current fields of one NeedFix, or pass needfix_ids to read
    several in one call; use aiworkhub_needfix_list to find ids or
    aiworkhub_needfix_events for its audit history.

    Measured 2026-10-09: 51 calls, avg 4 KB, max 12 KB, almost all of it the
    description and evidence bodies the filer wrote (NF-2026-01447). Each body
    whose own canonical bytes exceed ``core.NEEDFIX_BODY_MAX_BYTES`` is
    replaced by ``{summarized, bytes, length, sha256}`` so it stays
    addressable; a smaller body is returned verbatim and ``full=true`` returns
    every byte. With needfix_ids the reply is ``{items, count}`` in input
    order, each row folded the same way; an unknown id is its own row with
    ``ok: false`` and ``error`` and never fails the others.

    Args:
        needfix_id: NeedFix id, e.g. NF-2026-01447. Give exactly one of needfix_id and needfix_ids.
        full: Return every body byte verbatim instead of folding bodies over 1 KB to their identity; default false. Refused with needfix_ids.
        needfix_ids: Up to 25 distinct NeedFix ids, answered as {items, count} in input order.
    """
    refusal = _tool_metadata.needfix_ids_refusal(needfix_id, needfix_ids)
    if refusal is not None:
        return refusal
    if needfix_ids is None:
        return core.needfix_bodies_bounded(
            core.needfix_show(needfix_id), full=bool(full)
        )
    if full:
        return {"ok": False, "error": "full_not_allowed_with_needfix_ids"}
    items: list[dict] = []
    for raw_id in needfix_ids:
        row_id = str(raw_id).strip()
        try:
            items.append(core.needfix_bodies_bounded(core.needfix_show(row_id), full=False))
        except (needfix_store.NeedFixError, OSError, LookupError, TypeError, ValueError) as exc:
            items.append({"needfix_id": row_id, "ok": False, "error": str(exc)[:240]})
    return {"items": items, "count": len(items)}


@mcp.tool()
def aiworkhub_manager_needfix_draft(
    request_id: str,
    finding_id: str = "",
    check_id: str = "",
) -> dict[str, Any]:
    """READ-ONLY: draft the NeedFixes one request's own review evidence justifies.

    A NeedFix could not be drafted from the evidence that justifies it, so it
    was retyped. Measured 2026-09-08: of 204 manual filings, 76 had an accept/
    reject/status/collect result within the previous 15 calls, 43 carried a
    32-hex request id, and 355 of 540 typed identifiers (66%) appeared verbatim
    in the previous 15 tool results; 453 of 557 stored rows carry a hand-typed
    evidence dict at p50 549 B. Meanwhile 589 accepted-shape reviewer findings
    and 1,623 failed-gate payloads became a NeedFix only if someone retyped
    them, and reviewer cards are archived (1,796 so far), taking every
    unconverted finding with them.

    Everything returned is mechanical: title from the failing check id or the
    finding summary, kind and severity from the finding category through a
    fixed map, ``scope_files`` from the card's changed paths, ``evidence`` from
    ``terminal_review.evidence`` (error, returncode, declared command) plus the
    finding's own path/line/check_id, ``evidence_refs`` from the attempt
    -artifact manifest reference and this request id, and provenance
    ``{origin: server_draft, request_id, verified: false}``.

    The DESCRIPTION is deliberately empty -- it is your judgement about what to
    do, not a fact on the card, and this never invents one. Writes nothing:
    file a candidate with ``aiworkhub_needfix_add`` once you have written that
    description. ``finding_id`` / ``check_id`` narrow the draft to exactly one
    finding or one failing check.

    Args:
        request_id: Id of the launched request whose own review evidence to draft from; an unknown request returns request_not_found.
        finding_id: Optional id of one reviewer finding; narrows the draft to exactly that finding. Leave empty to draft every finding.
        check_id: Optional id of one failing check; narrows the draft to exactly that check. Leave empty to draft every failing check.
    """

    status = process_launcher.default_manager().status(request_id)
    if not isinstance(status, dict) or not status.get("ok"):
        return {
            "schema_id": needfix_store.NEEDFIX_DRAFT_SCHEMA_ID,
            "ok": False,
            "error": "request_not_found",
            "request_id": request_id,
            "state": str((status or {}).get("state") or "unknown"),
        }
    card = status.get("task_card")
    if not isinstance(card, dict):
        return {
            "schema_id": needfix_store.NEEDFIX_DRAFT_SCHEMA_ID,
            "ok": False,
            "error": "task_card_unreadable",
            "request_id": request_id,
            "task_id": str(status.get("task_id") or ""),
        }
    return needfix_store.draft_from_review_evidence(
        card, request_id=request_id, finding_id=finding_id, check_id=check_id
    )


@mcp.tool(name="aiworkhub_needfix_add")
def needfix_add(
    title: str,
    description: str,
    scope: str | None = None,
    provenance: dict | None = None,
    evidence: dict | None = None,
    status: typing.Annotated[str, _task_create_hint(
        "Accepted status values: " + ", ".join(sorted(needfix_store.STATUSES))
        + ". Defaults to captured; store lifecycle and authority gates still apply.",
        ["captured", "triaged"],
    )] = "captured",
    kind: typing.Annotated[str, _task_create_hint(
        "Accepted kind values: " + ", ".join(sorted(needfix_store.KINDS))
        + ". Case, surrounding space and known synonyms are normalized server-side.",
        ["bug", "improvement"],
    )] = "other",
    severity: typing.Annotated[str, _task_create_hint(
        "Accepted severity values: " + ", ".join(sorted(needfix_store.SEVERITIES)) + ".",
        ["medium", "high"],
    )] = "medium",
    tags: list[str] | None = None,
    scope_files: list[str] | None = None,
    scope_symbols: list[str] | None = None,
    evidence_refs: list[str] | None = None,
    readiness_score: int = 0,
    caused_by: dict | None = None,
) -> dict:
    """Manager-authority add of a NeedFix (dedupe-aware).

    ``kind`` must be one of: bug, feature, improvement, idea, technical_debt,
    optimization, benchmark_gap, documentation_drift, security_risk,
    investigation, roadmap_candidate, refactor, security, docs, other.
    Common synonyms are normalised server-side and reported as
    ``kind_normalized``: gap->improvement, defect->bug,
    performance->optimization, design->refactor, dead_code->technical_debt,
    test_coverage->improvement.
    ``severity`` must be one of: critical, high, medium, low, info.
    ``status`` defaults to captured; its authoritative choices are published
    in the field hint. Store lifecycle and manager authority still govern it.

    Replies with a receipt (``aiworkhub.needfix_add_receipt.v1``): id,
    dedupe_key, status, kind, severity, created_at, provenance.origin,
    ``deduped`` with ``existing_id`` when the dedupe key matched a live row
    (the existing row is returned, nothing new is written), kind_normalized.
    The row itself is one ``aiworkhub_needfix_show`` away.

    Args:
        title: Short title of the NeedFix; required, non-empty.
        description: Full description of the finding; required, non-empty, at most 200000 bytes.
        scope: Optional free-text scope label. With title and description it forms the dedupe key, so the same text under another scope is a separate row.
        provenance: Optional object describing where the finding came from; the server sets origin to manager_add when it is absent and marks the row verified. For a NeedFix made from an Exchange inbox row set exchange_problem_id to that problem id: converting or rejecting the NeedFix then reports converted/rejected to the hub, best effort.
        evidence: Optional evidence object, at most 500000 bytes serialized; omit when there is none.
        tags: Optional list of free-text tags.
        scope_files: Optional list of repository file paths this NeedFix concerns.
        scope_symbols: Optional list of code symbols this NeedFix concerns.
        evidence_refs: Optional list of evidence reference strings.
        readiness_score: Readiness score, an integer from 0 to 100; default 0.
        caused_by: Optional object naming the accepted outcome that introduced the defect: schema_id aiworkhub.accepted_outcome_identity.v1, repository_id, task_id, request_id and accepted_outcome_receipt. Verified against the canonical task store and write-once; omit if unknown.
    """
    if not core.writes_allowed():
        return {"ok": False, "error": "write_gate_closed"}
    canonical_kind, kind_normalized = needfix_store.normalize_kind(kind)
    before = _utc_now_iso()
    kwargs = {
        "title": title,
        "description": description,
        "scope": scope,
        "provenance": provenance,
        "evidence": evidence,
        "status": status,
        "kind": canonical_kind,
        "severity": severity,
        "tags": tags,
        "scope_files": scope_files,
        "scope_symbols": scope_symbols,
        "evidence_refs": evidence_refs,
        "readiness_score": readiness_score,
    }
    if caused_by is None:
        row = core.needfix_add(**kwargs)
    else:
        root = core.repo_root()
        readiness = task_store.storage_readiness(root)
        if not readiness.ready:
            raise needfix_store.NeedFixValidationError(
                "caused_by accepted outcome is unverifiable: canonical task store is not ready"
            )

        def verify(identity: Mapping[str, Any]) -> Mapping[str, Any] | None:
            events = task_store.get_task_events(root, str(identity["task_id"]), limit=100)
            for event in events:
                accepted = sdlc_outcome_metrics.accepted_outcome_identity(
                    {**event, "task_id": identity["task_id"]}, readiness.repo_id
                )
                if accepted == dict(identity):
                    return {**accepted, "outcome": "accepted"}
            return None

        row = needfix_store.add_needfix(
            root,
            **kwargs,
            caused_by=caused_by,
            repository_id=readiness.repo_id,
            verify_accepted_outcome=verify,
        )
    return _needfix_add_receipt(row, before=before, kind_normalized=kind_normalized)


@mcp.tool(name="aiworkhub_needfix_update")
def needfix_update(
    needfix_id: str,
    title: str | None = None,
    description: str | None = None,
    scope: str | None = None,
    kind: typing.Annotated[str | None, _task_create_hint(
        "Accepted kind values: " + ", ".join(sorted(needfix_store.KINDS))
        + ". None keeps the field; case, space and known synonyms normalize server-side.",
        ["bug", "improvement"],
    )] = None,
    severity: typing.Annotated[str | None, _task_create_hint(
        "Accepted severity values: " + ", ".join(sorted(needfix_store.SEVERITIES))
        + ". None keeps the field.",
        ["medium", "high"],
    )] = None,
    tags: list[str] | None = None,
    scope_files: list[str] | None = None,
    scope_symbols: list[str] | None = None,
    evidence: dict | None = None,
    evidence_refs: list[str] | None = None,
    readiness_score: int | None = None,
    evidence_patch: dict | None = None,
    evidence_refs_add: list[str] | None = None,
    evidence_refs_remove: list[str] | None = None,
    tags_add: list[str] | None = None,
    tags_remove: list[str] | None = None,
    scope_files_add: list[str] | None = None,
    scope_symbols_add: list[str] | None = None,
    fixes_signature: str | None = None,
    expected_updated_at: str | None = None,
) -> dict:
    """Manager update of mutable NeedFix fields.

    ``None`` keeps a field. ``evidence`` is an explicit FULL REPLACE of the
    evidence object; ``evidence_patch`` is a JSON merge patch (keys merged,
    nested objects merged, ``null`` deletes a key) applied server-side to the
    stored object, so one measurement can be added without re-sending the
    rest. The two are mutually exclusive. ``evidence_refs_add/remove``,
    ``tags_add/remove``, ``scope_files_add`` and ``scope_symbols_add`` edit
    the lists in place (add appends missing values, remove filters).
    ``expected_updated_at`` is optimistic concurrency: the update is refused
    (``needfix_update_stale``) when the stored ``updated_at`` differs.
    ``kind`` vocabulary and synonym normalisation are as in ``aiworkhub_needfix_add``.

    Replies with a delta receipt (``aiworkhub.needfix_update_receipt.v1``):
    id, status, fields_changed, updated_at, evidence_keys_after, event_id,
    kind_normalized. The ``updated`` audit event records the same
    fields_changed plus the evidence sha256 before and after.

    Args:
        needfix_id: Id of the NeedFix to update, e.g. NF-2026-01447; a NeedFix that is converting cannot be updated.
        title: New title; omit to keep the current one.
        description: New description; omit to keep the current one.
        scope: New free-text scope label; omit to keep the current one.
        tags: Full replacement tag list; omit to keep the current tags.
        scope_files: Full replacement list of repository file paths this NeedFix concerns; omit to keep the current list.
        scope_symbols: Full replacement list of code symbols this NeedFix concerns; omit to keep the current list.
        evidence: Full replacement evidence object, at most 500000 bytes serialized; refused together with evidence_patch. Omit to keep the stored evidence.
        evidence_refs: Full replacement list of evidence reference strings; omit to keep the current list.
        readiness_score: New readiness score, an integer from 0 to 100; omit to keep the current one.
        evidence_patch: JSON merge patch applied to the stored evidence: keys merge, nested objects merge, null deletes a key. Refused together with evidence.
        evidence_refs_add: Evidence reference strings to append when not already present.
        evidence_refs_remove: Evidence reference strings to remove when present.
        tags_add: Tags to append when not already present.
        tags_remove: Tags to remove when present.
        scope_files_add: Repository file paths to append to scope_files when not already present.
        scope_symbols_add: Code symbols to append to scope_symbols when not already present.
        expected_updated_at: Optimistic concurrency guard: the updated_at timestamp you last read; the update is refused as needfix_update_stale when the stored value differs.
        fixes_signature: The infra_blocked signature_class this NeedFix's fix clears (runtime_temp_permission, neighbour_tests_unrunnable or worker_mcp_connect_timeout); once it is resolved and the serving runtime contains its commit:/git: fix commits, cards blocked on that class are listed under retry_now. Empty string clears it; omit to keep it.
    """
    if not core.writes_allowed():
        return {"ok": False, "error": "write_gate_closed"}
    canonical_kind: str | None = None
    kind_normalized: dict[str, str] | None = None
    if kind is not None:
        canonical_kind, kind_normalized = needfix_store.normalize_kind(kind)
    # The patch/list-edit/concurrency parameters live on the store's
    # ``update_needfix``; ``core.needfix_update`` is the legacy field-only
    # forwarder, so this tool binds the store directly to the verified repo.
    row = needfix_store.update_needfix(
        core.repo_root(),
        needfix_id,
        title=title,
        description=description,
        scope=scope,
        kind=canonical_kind,
        severity=severity,
        tags=tags,
        scope_files=scope_files,
        scope_symbols=scope_symbols,
        evidence=evidence,
        evidence_refs=evidence_refs,
        readiness_score=readiness_score,
        evidence_patch=evidence_patch,
        evidence_refs_add=evidence_refs_add,
        evidence_refs_remove=evidence_refs_remove,
        tags_add=tags_add,
        tags_remove=tags_remove,
        scope_files_add=scope_files_add,
        scope_symbols_add=scope_symbols_add,
        expected_updated_at=expected_updated_at,
        fixes_signature=fixes_signature,
    )
    return _needfix_update_receipt(row, kind_normalized=kind_normalized)


NEEDFIX_TRANSITION_TOOL = needfix_store.TRANSITION_TOOL


@mcp.tool(name="aiworkhub_needfix_transition")
def needfix_transition(
    needfix_id: str = "",
    action: str = "",
    reason: str = "",
    readiness_score: int | None = None,
    duplicate_parent_id: str = "",
    confirm: bool = False,
    include_item: bool = False,
    promote_to: str = "",
    needfix_ids: list[str] | None = None,
    evidence: dict | None = None,
    evidence_refs: list[str] | None = None,
) -> dict:
    """Manager lifecycle move of one NeedFix or up to 25: triage, accept, reject, defer, resolve and more.

    Use this to triage and accept a captured NeedFix before converting it, or to
    reject, defer, mark duplicate or task_planned, resolve, or recover a
    conversion claim. Edit fields with aiworkhub_needfix_update and retire an item
    with aiworkhub_needfix_archive instead. Requires confirm=True and returns the transition
    receipt; ``server_tool`` names this tool.

    A task-less fix closes with action=resolve_verified (readiness_score=100,
    evidence, evidence_refs) or a `Resolves: NF-YYYY-NNNNN` commit trailer.
    With needfix_ids the reply is {results, succeeded, failed} and a refused
    row leaves the others applied.

    Args:
        needfix_id: ID to transition, e.g. NF-2026-01447; exactly one of this and needfix_ids.
        action: triage, accept, reject, duplicate, defer, task_planned, resolve, resolve_verified, or recover_conversion_claim.
        reason: Note, up to 1000 chars; required for recover_conversion_claim.
        readiness_score: Optional integer score from 0 to 100 for triage, accept or resolve_verified.
        duplicate_parent_id: Parent NeedFix ID for action=duplicate.
        confirm: Must be True to execute; anything else is refused without a write.
        include_item: True adds the full item detail to the receipt.
        promote_to: Optional; only "accepted", and only with action=triage, to triage and accept in one call.
        needfix_ids: Up to 25 distinct IDs, one result per id.
        evidence: Merge-patch object written before the transition; resolve_verified only.
        evidence_refs: Evidence reference strings to add; resolve_verified only.
    """
    # One transition path: the dashboard view owns the confirm rule, every gate
    # and the receipt; only the reporting tool name differs.
    result = dashboard_mcp_app.needfix_transition_view(
        needfix_id=needfix_id,
        action=action,
        reason=reason,
        readiness_score=readiness_score,
        duplicate_parent_id=duplicate_parent_id,
        confirm=confirm,
        include_item=include_item,
        promote_to=promote_to,
        needfix_ids=needfix_ids,
        evidence=evidence,
        evidence_refs=evidence_refs,
    )
    return {**result, "server_tool": NEEDFIX_TRANSITION_TOOL}


@mcp.tool(name="aiworkhub_needfix_archive")
def needfix_archive(needfix_id: str, reason: str | None = None) -> dict:
    """Explicitly archive (soft, audited, restorable) a NeedFix.

    Use this to retire a NeedFix from the active inbox; use aiworkhub_needfix_restore
    to bring an archived one back or aiworkhub_needfix_update to edit its fields
    instead.

    Args:
        needfix_id: NeedFix id, e.g. NF-2026-01447. A NeedFix that is converting cannot be archived; an already archived one is returned unchanged.
        reason: Optional free-text reason recorded in the archived audit event; omit if there is none.
    """
    return core.needfix_archive(needfix_id, reason=reason)


@mcp.tool(name="aiworkhub_needfix_restore")
def needfix_restore(needfix_id: str, target_status: str = "captured") -> dict:
    """Explicitly restore an archived NeedFix.

    Use this to bring an archived NeedFix back into the inbox; use
    aiworkhub_needfix_archive to retire an active one.

    Args:
        needfix_id: Id of an archived NeedFix, e.g. NF-2026-01447; a NeedFix in any other status is refused.
        target_status: Status to restore into: captured, triaged, accepted or deferred; default captured.
    """
    return core.needfix_restore(needfix_id, target_status=target_status)


@mcp.tool(name="aiworkhub_needfix_purge")
def needfix_purge(needfix_id: str, audit_reason: str) -> dict:
    """Audited hard delete of an already-archived NeedFix.

    Args:
        needfix_id: Id of an archived NeedFix, e.g. NF-2026-01447; only archived rows can be purged.
        audit_reason: Required non-blank reason, recorded in the purged audit event together with a snapshot of the deleted row.
    """
    return core.needfix_purge(needfix_id, audit_reason)


@mcp.tool()
def needfix_count(
    status: str | None = None,
    kind: str | None = None,
    severity: str | None = None,
    breakdown: bool = False,
) -> int | dict:
    """Deprecated alias of aiworkhub_needfix_list(count_only=true); call aiworkhub_needfix_list instead.

    Kept one release (NF-2026-02270). It returns the aiworkhub_needfix_list(count_only=true)
    answer as {count, derived, underived_reason} (with breakdown=true: {count,
    by_work_state, by_status, derived, underived_reason}) plus deprecated_alias_of
    naming aiworkhub_needfix_list.

    Args:
        status: Count only rows with this exact status, e.g. captured or accepted; archived rows are counted only when asked for here. Omit all three filters for the derived active count.
        kind: Count only rows of this exact kind, e.g. bug or improvement; any filter returns the raw row count instead of the derived active count.
        severity: Count only rows of this exact severity: critical, high, medium, low or info; any filter returns the raw row count.
        breakdown: Add by_work_state and by_status maps to the reply; default false.
    """
    result = needfix_list(
        status=status, kind=kind, severity=severity, count_only=True, breakdown=breakdown
    )
    if not isinstance(result, Mapping):
        result = {
            "count": int(result),
            "derived": getattr(result, "derived", None),
            "underived_reason": getattr(result, "underived_reason", None),
        }
    return _tool_metadata.deprecated_alias_reply("needfix_count", result)


@mcp.tool(name="aiworkhub_needfix_events")
def needfix_events(needfix_id: str, limit: int = 100) -> list[dict]:
    """List events for a NeedFix entry.

    Use this for one NeedFix's audit history; use aiworkhub_needfix_show for its
    current fields.

    Args:
        needfix_id: NeedFix id, e.g. NF-2026-01447.
        limit: Maximum events to return, newest first; default 100, clamped to 1-500.
    """
    return core.needfix_events(needfix_id, limit=limit)


@mcp.tool()
def aiworkhub_manager_sdlc_outcome_metrics(limit: int = 500) -> dict[str, Any]:
    """READ-ONLY: bounded outcome metrics from canonical task/review events.

    Args:
        limit: Maximum task-event rows read, newest accepted tasks first; default 500, clamped to 1-2000.
    """

    root = core.repo_root()
    readiness = task_store.storage_readiness(root)
    if not readiness.ready:
        return {
            "schema_id": sdlc_outcome_metrics.SCHEMA_ID,
            "ok": False,
            "readonly": True,
            "error": "canonical_task_store_not_ready",
            "reason": readiness.reason,
        }
    return sdlc_outcome_metrics.read_repository_metrics(
        root, repository_id=readiness.repo_id, limit=limit
    )


@mcp.tool()
def aiworkhub_manager_sdlc_case_create(
    case_id: str, request_id: str, links: dict[str, str] | None = None
) -> dict[str, Any]:
    """Create one repository-bound SDLC case under verified manager authority.

    Args:
        case_id: Id for the new case; required, non-blank. Replaying the same case_id, request_id and links is a no-op; the same case_id with other values conflicts.
        request_id: Caller-chosen id for this request; required, non-blank.
        links: Optional map of up to 16 string keys to string values, each at most 256 characters. The task_id key binds the case to that existing task, and a task can be bound to one case only.
    """
    return core.sdlc_case_create(case_id=case_id, request_id=request_id, links=links or {})


@mcp.tool()
def aiworkhub_manager_sdlc_stage_record(
    case_id: str,
    stage: str,
    state: str,
    payload: dict[str, Any],
    request_id: str,
) -> dict[str, Any]:
    """Append one bounded stage receipt under verified manager authority.

    Args:
        case_id: Id of an existing SDLC case in this repository.
        stage: Stage to record: plan, design, build, test, deploy or maintain.
        state: ready, blocked or unknown. ready is recorded only when the server proves this and every earlier stage from canonical receipts; not_applicable is refused.
        payload: JSON object of at most 16384 bytes. A ready stage accepts only its own evidence fields plus evidence_refs (build and test: task_id, request_id, claim_epoch); verdict keys such as passed are refused.
        request_id: Caller-chosen id for this receipt; required, non-blank. An exact replay returns the stored receipt; changed content under the same request_id conflicts.
    """
    return core.sdlc_stage_record(
        case_id=case_id,
        stage=stage,
        state=state,
        payload=payload,
        request_id=request_id,
    )


@mcp.tool()
def aiworkhub_manager_sdlc_case_get(case_id: str) -> dict[str, Any]:
    """READ-ONLY: bounded repository-bound case packet.

    Args:
        case_id: Id of an existing SDLC case in this repository; an unknown id is refused.
    """
    return core.sdlc_case_get(case_id=case_id)


@mcp.tool()
def aiworkhub_manager_sdlc_stage_packet(case_id: str, stage: str) -> dict[str, Any]:
    """READ-ONLY: return the current packet for one stage of an SDLC case.

    The packet carries the stage ``state`` (ready, blocked or unknown), ``source_refs``,
    the receipt hash and, once ready, the evidence the server proved from canonical
    receipts. Use it to check one stage; ``aiworkhub_manager_sdlc_case_get`` returns all
    six stages with the cycle verdict and ``aiworkhub_manager_sdlc_case_for_task`` finds
    the case bound to a task. An unknown case, a stage with no receipt, or a ready receipt
    that no longer re-proves reads as ``unknown`` with a ``reason``.

    Args:
        case_id: Id of an existing SDLC case in this repository; an unknown case reads as state unknown with reason case_not_found.
        stage: Stage to read: plan, design, build, test, deploy or maintain.
    """
    return core.sdlc_stage_packet(case_id=case_id, stage=stage)


@mcp.tool()
def aiworkhub_manager_sdlc_case_create_for_task(
    task_id: str, request_id: str
) -> dict[str, Any]:
    """Create the SDLC case bound to one canonical task under verified manager authority.

    Args:
        task_id: Id of an existing canonical task in this repository; the case id is derived from it, and a task can be bound to one case only.
        request_id: Caller-chosen id for this request; required, non-blank. Replaying the same task_id and request_id is a no-op.
    """
    return core.sdlc_case_create_for_task(task_id=task_id, request_id=request_id)


@mcp.tool()
def aiworkhub_manager_sdlc_case_for_task(task_id: str) -> dict[str, Any]:
    """READ-ONLY: bounded case packet bound to one canonical task, or a typed unknown.

    Args:
        task_id: Id of a canonical task in this repository; a task with no bound case returns state unknown.
    """
    return core.sdlc_case_for_task(task_id=task_id)


@mcp.tool(name="aiworkhub_needfix_preview_convert")
def needfix_preview_convert(
    needfix_id: str,
    task_plan: dict[str, Any] | None = None,
    include_plan: bool = False,
) -> dict:
    """Preview an explicit workforce-bound task conversion.

    The reply keeps ``plan_digest``, ``plan_digest_accepted_alone`` and
    ``validation_roles_requirement`` -- the three facts the commit decision
    actually turns on -- and folds the signed plan body to its identity plus
    title/runner/topic/work_kind and the allowed_writes and required_outputs
    counts. ``include_plan=true`` returns the plan verbatim. Measured
    2026-10-09 on NF-2026-01452: ~6 KB of plan echoed three times, because
    convert then refused ``plan_digest`` alone (NF-2026-01447). It no longer
    does, so the previewed plan never has to be resent.

    Args:
        needfix_id: NeedFix id, e.g. NF-2026-01447.
        task_plan: Task card fields that override the scope-derived default. An omitted runner is filled from aiworkhub_manager_workforce_rank top-1 (reply filled_from) and refused when the ranking names none. An omitted required_outputs defaults to the non-tests/ allowed_writes (all of them when every entry is a test), an omitted topic to the NeedFix scope or a title slug, and omitted validation_roles to one role per validation row (reproduction+regression for work_kind bugfix, else regression); the preview lists these under derived_fields and an explicit value always wins. An acceptance string becomes a one-item list, and stray action/task_id keys are dropped with a warning; every change is listed under plan_normalizations and plan_digest binds the normalized plan. Other unknown fields are refused. An optional evidence string (up to 16000 characters) is carried onto the created card; it is not part of plan_digest and a digest-only convert reuses the evidence this preview held.
        include_plan: Return the signed plan body verbatim instead of a summary of its identity and counts; default false.
    """
    task_plan, evidence = manager_card_amend.split_plan_evidence(task_plan)
    plan, normalizations, filled_from = _normalize_needfix_task_plan(needfix_id, task_plan)
    preview = core.needfix_preview_convert(needfix_id, task_plan=plan)
    reply = _needfix_plan_receipt(
        manager_card_amend.bind_preview_evidence(preview, evidence),
        include_plan=bool(include_plan),
        tool="needfix_preview_convert",
    )
    if isinstance(reply, dict) and (advisories := _plan_network_advisory_fields(preview)):
        reply = {**reply, **advisories}
    if isinstance(reply, dict) and (normalizations or filled_from):
        reply = dict(reply)
        reply["plan_normalizations"] = normalizations
        if filled_from:
            reply["filled_from"] = filled_from
        warnings = [item["warning"] for item in normalizations if item.get("warning")]
        if warnings:
            reply["warnings"] = [*list(reply.get("warnings") or []), *warnings]
    return reply


@mcp.tool(name="aiworkhub_needfix_convert")
def needfix_convert(
    needfix_id: str,
    task_plan: dict[str, Any] | None = None,
    plan_digest: str | None = None,
    include_plan: bool = False,
    launch: bool = False,
    launch_adapter_id: str = "",
) -> dict:
    """Convert an accepted NeedFix into a task card; ``task_plan`` alone commits in one call.

    With ``task_plan`` and no ``plan_digest`` this previews the plan and, only when
    the preview is convertible with no input refusal, commits it with the digest
    that preview returned, in the same call. A captured or triaged NeedFix whose
    task_plan names non-empty allowed_writes is auto-promoted to accepted (reason
    auto_promoted_by_convert) first. Any refusal returns the preview and commits
    nothing. ``plan_digest`` alone also commits the exact plan its preview signed;
    a digest this server no longer holds is refused with ``previewed_plan_unavailable``.
    The digest re-check is unchanged, so NeedFix drift still fails closed.

    Args:
        needfix_id: NeedFix id, e.g. NF-2026-01447.
        task_plan: Task card fields as in aiworkhub_needfix_preview_convert. Given without plan_digest, the plan is previewed and committed in one call.
        plan_digest: plan_digest from the matching aiworkhub_needfix_preview_convert; optional when task_plan is given. A digest this server no longer holds is refused.
        include_plan: Return the plan body verbatim instead of a summary of its identity and counts; default false.
        launch: Also launch a worker for the card this call committed, through aiworkhub_agent_launch_task; default false. Only a NEW commit launches; a refused or already-converted NeedFix never does, and the reply then carries launch with skipped set.
        launch_adapter_id: Adapter for that launch, passed through to aiworkhub_agent_launch_task; omit to let it derive the adapter. Refused with launch_adapter_requires_launch unless launch is true.
    """
    if launch_adapter_id and not launch:
        return {
            "ok": False,
            "committed": False,
            "error": "launch_adapter_requires_launch",
            "needfix_id": needfix_id,
        }
    # NF-2026-02241: ``evidence`` is a card field, not a NeedFix plan field, so
    # it is split off before the plan is normalized and signed.
    task_plan, evidence = manager_card_amend.split_plan_evidence(task_plan)
    # NF-2026-01920: a resent task_plan is normalized exactly as the preview
    # normalized it, so the digest the preview returned still binds.
    plan, normalizations, filled_from = _normalize_needfix_task_plan(needfix_id, task_plan)
    if task_plan and not plan_digest:
        return _needfix_launch_after_convert(
            _needfix_one_call_convert(
                needfix_id, plan, normalizations, filled_from, include_plan=bool(include_plan),
                evidence=evidence,
            ),
            launch=bool(launch), launch_adapter_id=launch_adapter_id,
        )
    evidence, evidence_refusal = manager_card_amend.convert_evidence_or_refusal(
        evidence, plan_digest
    )
    if evidence_refusal is not None:
        return _needfix_launch_after_convert(
            evidence_refusal, launch=bool(launch), launch_adapter_id=launch_adapter_id,
        )
    return _needfix_launch_after_convert(
        _needfix_plan_receipt(
            core.needfix_convert(
                needfix_id, task_plan=plan, plan_digest=plan_digest,
                **({"evidence": evidence} if evidence is not None else {}),
            ),
            include_plan=bool(include_plan),
            tool="needfix_convert",
        ),
        launch=bool(launch), launch_adapter_id=launch_adapter_id,
    )


def _plan_network_advisory_fields(preview: Any) -> dict[str, list]:
    """NF-2026-02514: ``{"advisories": [...]}`` when the plan a NeedFix preview signed needs the
    network in its objective/acceptance, else ``{}``. It reads the preview's normalized
    ``task_plan``, so an objective or acceptance defaulted from the NeedFix row is scanned too.
    Advisory only; the same detector ``core.create_task`` uses."""
    from .task_create_warnings import objective_network_advisory_fields

    plan = preview.get("task_plan") if isinstance(preview, dict) else None
    if not isinstance(plan, dict):
        return {}
    return objective_network_advisory_fields(plan.get("objective"), plan.get("acceptance"))


def _needfix_one_call_convert(
    needfix_id: str,
    plan: Any,
    normalizations: list[dict[str, str]],
    filled_from: dict[str, str],
    *,
    include_plan: bool,
    evidence: Any = None,
) -> dict:
    """Preview a task_plan and commit it with that preview's digest in one call.

    Commits only when the preview is convertible with no input refusal. Any other
    preview is returned with its refusal and ``committed`` false, and nothing is
    written.

    A captured or triaged NeedFix whose own task_plan names allowed_writes is
    promoted to accepted (reason auto_promoted_by_convert) first, but only when
    the preview's sole refusal is that row's status. The preview is then taken
    again and the second preview alone decides the commit. A verified manager_add
    row is already convertible and never takes the promotion step.

    Promotion and the create are two writes, not one. A commit that fails after
    promotion leaves the row accepted, the same state the manual triage+accept
    path leaves, and a retry converts it. ``auto_promoted`` is true whenever
    promotion ran, including when the second preview then refuses.
    """
    preview = core.needfix_preview_convert(needfix_id, task_plan=plan)
    refusal = preview.get("refusal_reason")
    status_refusal = needfix_store._conversion_refusal_reason(
        needfix_id, str(preview.get("current_status") or "")
    )
    promoted = False
    if preview.get("auto_promote") and (not refusal or refusal == status_refusal):
        needfix_store.promote_for_scoped_convert(core.repo_root(), needfix_id, plan)
        promoted = True
        preview = core.needfix_preview_convert(needfix_id, task_plan=plan)
    preview = manager_card_amend.bind_preview_evidence(preview, evidence)
    digest = preview.get("plan_digest")
    if not digest or not preview.get("convertible") or preview.get("refusal_reason"):
        reply = dict(
            _needfix_plan_receipt(preview, include_plan=include_plan, tool="needfix_preview_convert")
        )
        reply["committed"] = False
    else:
        reply = dict(core.needfix_convert(
            needfix_id, task_plan=plan, plan_digest=str(digest),
            **({"evidence": evidence} if evidence is not None else {}),
        ))
        reply["plan_digest"] = digest
        reply["committed"] = True
        reply = dict(
            _needfix_plan_receipt(reply, include_plan=include_plan, tool="needfix_convert")
        )
    if promoted:
        reply["auto_promoted"] = True
    reply["plan_normalizations"] = normalizations
    reply.update(_plan_network_advisory_fields(preview))
    if filled_from:
        reply["filled_from"] = filled_from
    warnings = [item["warning"] for item in normalizations if item.get("warning")]
    if warnings:
        reply["warnings"] = [*list(reply.get("warnings") or []), *warnings]
    return reply


def _needfix_new_commit_task_id(reply: dict) -> tuple[str, str]:
    """Return ``(task_id, "")`` for a conversion that committed a NEW card in this call.

    Otherwise return ``("", skipped)`` with skipped ``already_converted`` or ``not_committed``.
    """
    if reply.get("already_converted"):
        return "", "already_converted"
    task_id = str(reply.get("converted_task_id") or "")
    if reply.get("committed") is False or reply.get("ok") is False or not task_id:
        return "", "not_committed"
    return task_id, ""


def _needfix_launch_after_convert(reply: dict, *, launch: bool, launch_adapter_id: str) -> dict:
    """Launch the card a conversion committed in this call, through the launch tool.

    The conversion has already happened. A launch refusal or exception is reported
    under ``launch`` and never undoes ``committed``. With launch false the reply is
    returned untouched.
    """
    if not launch:
        return reply
    task_id, skipped = _needfix_new_commit_task_id(reply)
    if skipped:
        reply["launch"] = {"ok": False, "skipped": skipped}
        return reply
    adapter_kwargs = {"adapter_id": launch_adapter_id} if launch_adapter_id else {}
    try:
        reply["launch"] = aiworkhub_agent_launch_task(task_id=task_id, **adapter_kwargs)
    except Exception as exc:  # the commit stands; the failure is reported, not raised
        reply["launch"] = {
            "ok": False,
            "error": "launch_exception",
            "blocked_reason": f"{type(exc).__name__}: {exc}",
        }
    return reply


@mcp.tool(name="aiworkhub_needfix_link_existing_task")
def needfix_link_existing_task(
    needfix_id: str, existing_task_id: str, integrated_commit: str = ""
) -> dict:
    """Manager-only: atomically link a NeedFix to an existing, finished, accepted task.

    Args:
        needfix_id: NeedFix id, e.g. NF-2026-01447.
        existing_task_id: Id of an existing task in this repository; the NeedFix must be accepted or task_planned. Re-linking the same task is a no-op; a different task conflicts.
        integrated_commit: Optional commit sha (7-40 hex characters) that must be reachable from HEAD; required to link an archived superseded task, and a verified commit resolves the NeedFix. Default empty.
    """
    return core.needfix_link_existing_task(needfix_id, existing_task_id, integrated_commit)


@mcp.tool(name="aiworkhub_needfix_reopen_superseded_task_link")
def needfix_reopen_superseded_task_link(needfix_id: str, reason: str) -> dict:
    """Manager-only: reopen a NeedFix whose exact linked task was superseded.

    Args:
        needfix_id: NeedFix id, e.g. NF-2026-01447.
        reason: Required non-blank explanation, at most 4096 bytes, recorded in the audit event.
    """
    return core.needfix_reopen_superseded_task_link(needfix_id, reason)


# --- Roadmap MCP manager tools (repository-native; never launch workers) ---


@mcp.tool(name="aiworkhub_roadmap_list")
def roadmap_list(
    status: str | None = None,
    include_archived: bool = False,
    limit: int = 100,
    offset: int = 0,
    full: bool = False,
    query: str = "",
) -> list[dict]:
    """List bounded repository Roadmap outcomes; outcome and acceptance bodies fold to their identity.

    Measured: the same rows aiworkhub_roadmap_snapshot(limit=60) returned were 174 KB, 61% outcome and acceptance bodies (NF-2026-01726). By default both fold to ``{summarized, bytes, length, sha256}``; ``full=true`` or ``aiworkhub_roadmap_show`` gives the full row.

    Args:
        status: Only outcomes in this status: proposed, approved, in_progress, blocked, deferred, completed or archived. Omit to list every non-archived outcome.
        include_archived: With no status filter, also return archived outcomes; default false.
        limit: Maximum outcomes to return; default 100, clamped to 1-500.
        offset: Number of outcomes to skip, for paging; default 0.
        full: Return every outcome and acceptance body verbatim instead of folding each to its identity; default false.
        query: Case-insensitive substring of the id or title, applied before limit/offset; empty (default) lists everything.
    """
    rows = core.roadmap_list(
        status=status,
        include_archived=include_archived,
        limit=limit,
        offset=offset,
        query=query,
    )
    if full:
        return rows
    return [_fold_roadmap_bodies(row) for row in rows]


_ROADMAP_FOLD_KEYS = ("outcome", "acceptance")


def _fold_roadmap_bodies(row: dict) -> dict:
    folded = dict(row)
    for key in _ROADMAP_FOLD_KEYS:
        value = folded.get(key)
        if not isinstance(value, (str, list, dict)) or not value:
            continue
        size, digest = core._evidence_identity(value)
        folded[key] = {
            "summarized": True,
            "bytes": size,
            "length": len(value),
            "sha256": digest,
        }
    return folded


@mcp.tool(name="aiworkhub_roadmap_show")
def roadmap_show(roadmap_id: str) -> dict:
    """Show one Roadmap outcome.

    Use this for one outcome's stored fields by id; use aiworkhub_roadmap_list to
    find ids or aiworkhub_roadmap_snapshot for every outcome joined to its linked
    tasks.

    Args:
        roadmap_id: Roadmap outcome id in the form RM-YYYY-NNNNN, e.g. RM-2026-00001.
    """
    return core.roadmap_show(roadmap_id)


@mcp.tool(name="aiworkhub_roadmap_events")
def roadmap_events(roadmap_id: str, limit: int = 100) -> list[dict]:
    """List bounded audit events for one Roadmap outcome.

    Args:
        roadmap_id: Roadmap outcome id in the form RM-YYYY-NNNNN, e.g. RM-2026-00001.
        limit: Maximum events to return, newest first; default 100, clamped to 1-500.
    """
    return core.roadmap_events(roadmap_id, limit=limit)


@mcp.tool(name="aiworkhub_roadmap_snapshot")
def roadmap_snapshot(
    limit: int = 200, include_archived: bool = False, full: bool = False
) -> dict:
    """Return the Roadmap with each outcome joined to the live status of its linked tasks.

    Measured: ``limit=60`` replied 174 KB, 61% of it the outcome and acceptance bodies (NF-2026-01726). By default each row's ``outcome`` and ``acceptance`` fold to ``{summarized, bytes, length, sha256}``; ``full=true`` or ``aiworkhub_roadmap_show`` gives the full row.

    Use this to see what is done, blocked or ready across the roadmap in one call. The
    other roadmap tools return stored fields only: ``aiworkhub_roadmap_list`` the outcome
    rows, ``aiworkhub_roadmap_show`` one outcome with its stored fields. Read-only.

    The reply's ``schema_id`` is the version 1 roadmap snapshot schema; it carries ``total``
    and ``active`` outcome counts, ``status_counts``, ``items`` (up to ``limit`` outcome
    rows) and ``truncated``.
    Each row is the stored outcome plus ``tasks`` (task id and live status, or ``missing``
    / ``purged:<status>`` once the task record is gone), ``linked_total``, ``accepted``
    (finished tasks), ``unresolved`` (the rest), ``dependency_blockers`` and
    ``dependency_ready``.

    Args:
        limit: Maximum outcome rows to return; default 200, clamped to 1-500. The reply's truncated flag says whether rows were left out.
        include_archived: Also include archived outcomes in the rows and counts; default false.
        full: Return every outcome and acceptance body verbatim instead of folding each to its identity; default false.
    """
    snapshot = core.roadmap_snapshot(limit=limit, include_archived=include_archived)
    if full:
        return snapshot
    result = dict(snapshot)
    result["items"] = [_fold_roadmap_bodies(row) for row in snapshot.get("items") or []]
    return result


@mcp.tool(name="aiworkhub_roadmap_add")
def roadmap_add(
    title: str,
    outcome: str,
    priority: str = "medium",
    milestone: str = "",
    acceptance: list[str] | None = None,
    needfix_ids: list[str] | None = None,
    depends_on: list[str] | None = None,
    provenance: dict | None = None,
    evidence_refs: list[str] | None = None,
) -> dict:
    """Manager-only Roadmap proposal; does not create or launch a task.

    Args:
        title: Short outcome title; required, at most 1000 bytes.
        outcome: What the roadmap item should achieve; required, at most 100000 bytes.
        priority: critical, high, medium or low; default medium.
        milestone: Free-text milestone label, truncated to 500 characters; default empty.
        acceptance: Acceptance criteria, up to 100 non-blank strings; completing the outcome later requires at least one.
        needfix_ids: NeedFix ids (NF-YYYY-NNNNN) behind this outcome; each NeedFix must already be accepted, task_planned, task_created or resolved.
        depends_on: Roadmap ids (RM-YYYY-NNNNN) that must exist and be completed before this outcome can be approved, started or completed.
        provenance: Free-form JSON object recording where the proposal came from; the server adds origin and verified=true.
        evidence_refs: Evidence reference strings, up to 200; completing an outcome that has no linked task needs at least one.
    """
    return core.roadmap_add(
        title,
        outcome,
        priority=priority,
        milestone=milestone,
        acceptance=acceptance,
        needfix_ids=needfix_ids,
        depends_on=depends_on,
        provenance=provenance,
        evidence_refs=evidence_refs,
    )


@mcp.tool(name="aiworkhub_roadmap_transition")
def roadmap_transition(
    roadmap_id: str,
    target_status: str,
    reason: str,
    lost_task_commits: dict[str, str] | None = None,
) -> dict:
    """Manager-only guarded Roadmap lifecycle transition.

    Use this to change an outcome's status; use aiworkhub_roadmap_link_task to
    attach a task without changing status.

    Args:
        roadmap_id: Roadmap outcome id in the form RM-YYYY-NNNNN, e.g. RM-2026-00001.
        target_status: Status to move to: approved, in_progress, blocked, deferred, completed or archived; a move the current status does not allow is refused.
        reason: Required non-blank explanation, at most 4000 bytes, recorded in the audit event.
        lost_task_commits: Only with target_status=completed: {task_id: commit_sha} for linked tasks whose card no longer exists (no live card, no retired record); each commit must be a real commit reachable from HEAD and is recorded as task_retired evidence. Live, unlinked or unverifiable entries are refused.
    """
    return core.roadmap_transition(
        roadmap_id, target_status, reason=reason, lost_task_commits=lost_task_commits
    )


@mcp.tool(name="aiworkhub_roadmap_link_task")
def roadmap_link_task(roadmap_id: str, task_id: str) -> dict:
    """Link one existing canonical task to a Roadmap outcome.

    Use this to attach a task to an outcome; use aiworkhub_roadmap_transition to
    change the outcome's status.

    Args:
        roadmap_id: Roadmap outcome id in the form RM-YYYY-NNNNN, e.g. RM-2026-00001.
        task_id: Id of an existing canonical task in this repository; an already-linked task is not duplicated.
    """
    return core.roadmap_link_task(roadmap_id, task_id)


# --- Wave mini-roadmap authoring (NF-2026-00987) ---
# Manager-only writes through roadmap_store; none of them can complete a wave:
# roadmap_store.reconcile_wave_completion stays the only, evidence-only path.


def _wave_reply(receipt: dict) -> dict:
    """Fold each returned outcome row's bodies so a wave receipt stays bounded."""
    reply = dict(receipt)
    for key in ("wave", "superseded"):
        if isinstance(reply.get(key), dict):
            reply[key] = _fold_roadmap_bodies(reply[key])
    return reply


@mcp.tool(name="aiworkhub_roadmap_wave_open")
def roadmap_wave_open(
    milestone: str,
    title: str,
    goals: list[dict] | None = None,
    acceptance: list[str] | None = None,
    supersedes: str = "",
    outcome: str = "",
) -> dict:
    """Manager-only: open a wave, an in_progress Roadmap outcome whose goals target one release milestone.

    Use this instead of aiworkhub_roadmap_add with hand-written wave_goals provenance; use
    aiworkhub_roadmap_wave_rollover to replace the current wave at a release. Replies
    ``{state: applied | already_applied | refused, reason, wave, item_revision}``; the same
    arguments again return the wave they opened. A wave never completes here: only accepted
    task evidence completes it.

    Args:
        milestone: Target version X.Y.Z, optional v prefix, e.g. 0.13.18; a second active wave for the same milestone is refused.
        title: Short wave title; required, at most 1000 bytes.
        goals: New goals as [{id, label, acceptance_indices?}]; id is letters, digits and _.:- (at most 64 characters), label at most 120 characters, acceptance_indices 1-based criterion numbers. At most 24 goals including carried ones; each new goal starts with no task.
        acceptance: Acceptance criteria, 1-100 non-blank strings; the wave completes only when every criterion is mapped to a goal whose tasks are all accepted.
        supersedes: Roadmap id (RM-YYYY-NNNNN) of the active wave this one replaces; its goals not yet accepted move here with their tasks and it is archived with a superseded_by event. Empty (default) replaces nothing.
        outcome: What the wave delivers; default "Wave <milestone>: <title>".
    """
    return _wave_reply(
        roadmap_store.open_wave(
            core.repo_root(),
            milestone=milestone,
            title=title,
            goals=goals,
            acceptance=acceptance,
            supersedes=supersedes,
            outcome=outcome,
        )
    )


@mcp.tool(name="aiworkhub_roadmap_wave_goal_upsert")
def roadmap_wave_goal_upsert(
    roadmap_id: str,
    goal_id: str,
    label: str,
    expected_revision: str,
    acceptance_indices: list[int] | None = None,
) -> dict:
    """Manager-only: add a goal to an active wave or change its label and criterion mapping.

    Use this to edit wave goals; use aiworkhub_roadmap_wave_attach to give a goal tasks and
    aiworkhub_roadmap_wave_goal_remove to drop one. A goal that already reads exactly so is
    already_applied; any other edit made from a stale revision is refused with the current one.

    Args:
        roadmap_id: Wave outcome id in the form RM-YYYY-NNNNN.
        goal_id: Goal id; letters, digits and _.:-, at most 64 characters. An unknown id adds a new goal with no task.
        label: Goal label shown in the wave checklist; required, at most 120 characters.
        expected_revision: The wave's item_revision this edit was decided from, as returned by aiworkhub_roadmap_wave_status or a previous wave tool.
        acceptance_indices: 1-based numbers of the wave's acceptance criteria this goal proves; omit to keep the goal's current mapping.
    """
    return _wave_reply(
        roadmap_store.upsert_goal(
            core.repo_root(),
            roadmap_id=roadmap_id,
            goal_id=goal_id,
            label=label,
            expected_revision=expected_revision,
            acceptance_indices=acceptance_indices,
        )
    )


@mcp.tool(name="aiworkhub_roadmap_wave_goal_remove")
def roadmap_wave_goal_remove(
    roadmap_id: str,
    goal_id: str,
    expected_revision: str,
    force: bool = False,
    reason: str = "",
) -> dict:
    """Manager-only: remove one goal from an active wave; its tasks stay in the outcome's task history.

    Use this to drop a goal; use aiworkhub_roadmap_wave_goal_upsert to rename one. A goal still
    holding a task that is not canonically accepted is removed only with force=true and a
    reason, both recorded in the wave_goal_removed event. The last goal cannot be removed.

    Args:
        roadmap_id: Wave outcome id in the form RM-YYYY-NNNNN.
        goal_id: Id of the goal to remove.
        expected_revision: The wave's item_revision this removal was decided from; a stale revision is refused.
        force: Remove even though the goal holds unaccepted tasks; default false.
        reason: Why the goal is removed; required with force when tasks are unaccepted, at most 4000 bytes.
    """
    return _wave_reply(
        roadmap_store.remove_goal(
            core.repo_root(),
            roadmap_id=roadmap_id,
            goal_id=goal_id,
            expected_revision=expected_revision,
            force=force,
            reason=reason,
        )
    )


@mcp.tool(name="aiworkhub_roadmap_wave_attach")
def roadmap_wave_attach(
    roadmap_id: str,
    goal_id: str,
    task_id: str = "",
    needfix_id: str = "",
) -> dict:
    """Manager-only: attach one existing task to an active wave goal as a current task, with no predecessor.

    Use this for a goal's first task or to bind an existing card; a successor that replaces a
    goal's task is declared with wave_goal_binding on aiworkhub_task_create instead. Writes the
    goal, the outcome's task_ids and one wave_goal_task_attached event in one transaction; the
    same attach again is already_applied.

    Args:
        roadmap_id: Wave outcome id in the form RM-YYYY-NNNNN.
        goal_id: Id of the goal that gains the task.
        task_id: Id of an existing task in this repository; give exactly one of task_id and needfix_id.
        needfix_id: NeedFix id (NF-YYYY-NNNNN) whose converted_task_id is attached; refused while the NeedFix has no converted task.
    """
    return _wave_reply(
        roadmap_store.attach_goal_task(
            core.repo_root(),
            roadmap_id=roadmap_id,
            goal_id=goal_id,
            task_id=task_id,
            needfix_id=needfix_id,
        )
    )


@mcp.tool(name="aiworkhub_roadmap_wave_status")
def roadmap_wave_status(wave_id: str = "") -> dict:
    """READ-ONLY: the current wave checklist plus one wave's evidence-only completion verdict.

    Use this before aiworkhub_roadmap_wave_goal_upsert or aiworkhub_roadmap_wave_goal_remove to
    read a wave's goals and item_revision; it never writes, so it never completes a wave.
    Replies ``current_wave`` (the projection the dashboard shows,
    against the installed version), ``wave`` (goals, task ids and item_revision) and
    ``completion`` (completed, pending_evidence or unknown with a typed reason). Bounded to 32
    active waves of at most 24 goals with 16 tasks each.

    Args:
        wave_id: Roadmap id (RM-YYYY-NNNNN) of the wave to judge; empty (default) judges the projected current wave.
    """
    from . import __version__ as installed_version

    return roadmap_store.wave_status(
        core.repo_root(), installed_version=installed_version, wave_id=wave_id
    )


@mcp.tool(name="aiworkhub_roadmap_wave_rollover")
def roadmap_wave_rollover(
    next_milestone: str,
    title: str = "",
    acceptance: list[str] | None = None,
) -> dict:
    """Manager-only: open the next wave at a release, superseding the current active wave.

    Exactly aiworkhub_roadmap_wave_open(milestone=next_milestone, supersedes=<current wave>):
    the current wave's goals not yet accepted move to the new wave with their tasks, and the
    current wave is archived with a superseded_by event. Use this after a release tag instead
    of retargeting a wave by hand. A current wave already at next_milestone is already_applied.

    Args:
        next_milestone: Version the new wave targets, X.Y.Z; must be later than the current wave's milestone.
        title: New wave title; default "Wave <next_milestone>".
        acceptance: New acceptance criteria; omit to keep the current wave's, so carried goals keep their criterion mapping.
    """
    return _wave_reply(
        roadmap_store.rollover_wave(
            core.repo_root(),
            next_milestone=next_milestone,
            title=title,
            acceptance=acceptance,
        )
    )


# NF-2026-00964: each pre-rename needfix_*/roadmap_* name stays callable until
# 0.14.0 as a rename alias of its aiworkhub_-prefixed tool. The module attribute
# is never rebound, so server.<pre-rename name> stays the canonical function.
for _renamed_tool in _tool_metadata.MCP_PREFIX_RENAMED_TOOLS:
    register_deprecated_alias(_renamed_tool, globals()[_renamed_tool])
del _renamed_tool


# NF-2026-01988: registration is complete; later imports execute normally.
if _deferred_import_finder in sys.meta_path:
    sys.meta_path.remove(_deferred_import_finder)


if __name__ == "__main__":
    main()
