"""NF-2026-02842: the manager router is listed, so every callable-only manager tool is reachable from tools/list."""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
for _entry in (_ROOT / "src", _ROOT / "tests"):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

import test_manager_lean_profile_nf02521 as nf02521  # noqa: E402 - owner of the pinned lean set
import test_mcp_tool_profiles_rm00078 as rm00078  # noqa: E402 - owner of the pinned listed counts

from aiworkhub import mcp_tool_metadata, server  # noqa: E402

_ROUTER = mcp_tool_metadata.MANAGER_ROUTER_TOOL
_MANAGER = mcp_tool_metadata.MCP_PROFILE_MANAGER
_LISTED = mcp_tool_metadata.MCP_VISIBILITY_LISTED
_CALLABLE = mcp_tool_metadata.MCP_VISIBILITY_CALLABLE
_RECIPE_TOOLS = ("aiworkhub_manager_recipe_register", "aiworkhub_manager_recipe_unregister")


def _names(profile: str, visibility: str) -> set[str]:
    return {
        name
        for name in mcp_tool_metadata.MCP_TOOL_PROFILES
        if mcp_tool_metadata.tool_profile_visibility(name, profile) == visibility
    }


def test_router_is_listed_on_manager_and_stays_deferred() -> None:
    assert dict(mcp_tool_metadata.MCP_TOOL_PROFILES[_ROUTER]) == {_MANAGER: _LISTED}
    assert server.mcp_tool_listed(_ROUTER, _MANAGER)
    for surface, hot in mcp_tool_metadata.MCP_ALWAYS_LOAD_HOT_SET.items():
        assert _ROUTER not in hot, surface


def test_recipe_tools_stay_callable_only() -> None:
    for name in _RECIPE_TOOLS:
        assert dict(mcp_tool_metadata.MCP_TOOL_PROFILES[name]) == {_MANAGER: _CALLABLE}, name


def test_every_callable_only_manager_tool_is_reachable_through_the_listed_router(monkeypatch) -> None:
    callable_only = _names(_MANAGER, _CALLABLE)
    assert set(_RECIPE_TOOLS) <= callable_only
    assert server.mcp_tool_listed(_ROUTER, _MANAGER)
    # Spies replace the targets: the real router gate runs, no real tool does. The write gate is
    # opened because a write-gated tool is unreachable by any route while writes are disabled.
    monkeypatch.setattr(server, "_WRITE_GATE_SKIPPED", set())
    for name in sorted(callable_only):
        reply = {"ok": True, "spy": name}
        monkeypatch.setitem(server._MCP_TOOL_FUNCTIONS, name, lambda _reply=reply: _reply)
        assert server.manager_call_dispatch(name, {}) is reply, name


def test_router_description_names_the_exchange_and_hub_mail_tools() -> None:
    # A client that defers tools searches names and descriptions; an unlisted tool is found here or never.
    described = server.aiworkhub_manager_call.__doc__ or ""
    names = {name for name in _names(_MANAGER, _CALLABLE) if "_exchange_" in name or "_hub_mail_" in name}
    assert len(names) == 6
    assert not [name for name in sorted(names) if name not in described]


def test_ceiling_is_the_measured_manager_count() -> None:
    assert len(_names(_MANAGER, _LISTED)) == mcp_tool_metadata.MANAGER_LISTED_CEILING


def test_lean_worker_and_dashboard_listed_sets_are_unchanged() -> None:
    assert _names(mcp_tool_metadata.MCP_PROFILE_MANAGER_LEAN, _LISTED) == nf02521._EXPECTED_LEAN_LISTED
    for profile in (mcp_tool_metadata.MCP_PROFILE_WORKER, mcp_tool_metadata.MCP_PROFILE_DASHBOARD):
        assert len(_names(profile, _LISTED)) == rm00078._LISTED_COUNTS[profile], profile
        assert mcp_tool_metadata.tool_profile_visibility(_ROUTER, profile) is None, profile
