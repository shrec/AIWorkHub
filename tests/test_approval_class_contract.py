"""Contract: every confirm-gated MCP tool declares one approval action class.

``TOOL_APPROVAL_CLASS`` (mcp_tool_metadata) must name exactly the MCP tools
whose function takes a ``confirm`` parameter, in ``aiworkhub.server`` and
``aiworkhub.dashboard_mcp_app``, each with an APPROVAL_ACTION_CLASSES value.
"""

from __future__ import annotations

import inspect
from typing import Any

from aiworkhub import dashboard_mcp_app, mcp_tool_metadata, server
from aiworkhub.task_decomposition import APPROVAL_ACTION_CLASSES

CONFIRM_PARAMETER = "confirm"


class _RecordingMcp:
    """FastMCP-style ``tool(name=...)`` decorator factory that records functions."""

    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}

    def tool(self, *args: Any, **kwargs: Any):
        def decorate(function: Any) -> Any:
            self.tools[str(kwargs.get("name") or function.__name__)] = function
            return function

        return decorate


def _takes_confirm(function: Any) -> bool:
    try:
        return CONFIRM_PARAMETER in inspect.signature(function).parameters
    except (TypeError, ValueError):
        return False


def _dashboard_tools() -> dict[str, Any]:
    recorder = _RecordingMcp()
    dashboard_mcp_app.register(recorder)
    return recorder.tools


def _server_tools() -> dict[str, Any]:
    tools: dict[str, Any] = {}
    for name in mcp_tool_metadata.MCP_TOOL_PROFILES:
        # Deprecated aliases share their canonical tool's function and approval class.
        if name.startswith(mcp_tool_metadata.MCP_DASHBOARD_TOOL_PREFIX) or (
            name in mcp_tool_metadata.MCP_TOOL_ALIASES
        ):
            continue
        function = getattr(server, name, None)
        if function is None and name.startswith("aiworkhub_"):
            bare = name[len("aiworkhub_"):]
            if bare in mcp_tool_metadata.MCP_PREFIX_RENAMED_TOOLS:
                function = getattr(server, bare, None)
        if callable(function):
            tools[name] = function
    for name, function in vars(server).items():
        if (
            name.startswith("aiworkhub_")
            and inspect.isfunction(function)
            and function.__module__ == server.__name__
        ):
            tools.setdefault(name, function)
    return tools


def _confirm_gated_tools() -> dict[str, str]:
    found: dict[str, str] = {}
    for module_name, tools in (
        ("aiworkhub.server", _server_tools()),
        ("aiworkhub.dashboard_mcp_app", _dashboard_tools()),
    ):
        for name, function in tools.items():
            if _takes_confirm(function):
                found[name] = module_name
    return found


def test_discovery_sees_both_modules() -> None:
    found = _confirm_gated_tools()
    assert found.get("aiworkhub_dashboard_storage_purge") == "aiworkhub.dashboard_mcp_app"
    assert found.get("aiworkhub_storage_recover_stranded_worktrees") == "aiworkhub.server"


def test_every_confirm_gated_tool_is_mapped() -> None:
    found = _confirm_gated_tools()
    missing = sorted(
        f"{name} ({found[name]})"
        for name in found
        if name not in mcp_tool_metadata.TOOL_APPROVAL_CLASS
    )
    assert not missing, f"confirm-gated tools missing from TOOL_APPROVAL_CLASS: {missing}"


def test_mapped_classes_are_valid_approval_action_classes() -> None:
    invalid = {
        name: value
        for name, value in mcp_tool_metadata.TOOL_APPROVAL_CLASS.items()
        if value not in APPROVAL_ACTION_CLASSES
    }
    assert not invalid, (
        f"TOOL_APPROVAL_CLASS values outside APPROVAL_ACTION_CLASSES {APPROVAL_ACTION_CLASSES}: {invalid}"
    )


def test_purge_tools_are_destructive_storage() -> None:
    wrong = {
        name: value
        for name, value in mcp_tool_metadata.TOOL_APPROVAL_CLASS.items()
        if "purge" in name and value != "destructive_storage"
    }
    assert not wrong, f"purge tools must map to destructive_storage: {wrong}"


def test_no_stale_approval_class_entries() -> None:
    found = _confirm_gated_tools()
    stale = sorted(name for name in mcp_tool_metadata.TOOL_APPROVAL_CLASS if name not in found)
    assert not stale, f"TOOL_APPROVAL_CLASS names no confirm-gated tool: {stale}"
