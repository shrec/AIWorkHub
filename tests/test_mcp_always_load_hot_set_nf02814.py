"""NF-2026-02814: a small per-surface hot set carries ``anthropic/alwaysLoad``.

Claude Code loads a tools/list entry with ``_meta["anthropic/alwaysLoad"] = true``
upfront instead of deferring it behind ToolSearch. The manager builder
(``server._stdio_tools_list``) and the worker builder (``stdio_fastmcp`` tools/list)
both stamp it through ``mcp_tool_metadata.with_always_load``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aiworkhub import mcp_tool_metadata, stdio_fastmcp  # noqa: E402

KEY = "anthropic/alwaysLoad"
BUDGET = 32768
HOT = mcp_tool_metadata.MCP_ALWAYS_LOAD_HOT_SET
MANAGER_HOT = HOT[mcp_tool_metadata.MCP_HOT_SURFACE_MANAGER]
WORKER_HOT = HOT[mcp_tool_metadata.MCP_HOT_SURFACE_WORKER]


@pytest.fixture()
def fallback_server(monkeypatch):
    """Import ``aiworkhub.server`` on its bounded stdlib MCP backend, manager surface."""

    monkeypatch.setenv("AIWORKHUB_MCP_STDIO_BACKEND", "stdlib")
    monkeypatch.setenv("AIWORKHUB_MCP_SURFACE", "manager")
    package = sys.modules.get("aiworkhub")
    saved_module = sys.modules.pop("aiworkhub.server", None)
    sentinel = object()
    saved_attr = package.__dict__.pop("server", sentinel) if package is not None else sentinel
    from aiworkhub import server as server_module

    yield server_module

    sys.modules.pop("aiworkhub.server", None)
    if saved_module is not None:
        sys.modules["aiworkhub.server"] = saved_module
    if package is not None:
        if saved_attr is sentinel:
            package.__dict__.pop("server", None)
        else:
            package.__dict__["server"] = saved_attr


def _compact_bytes(entries: list[dict]) -> int:
    return len(json.dumps(entries, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _assert_surface(entries: list[dict], hot: frozenset[str]) -> list[dict]:
    names = [entry["name"] for entry in entries]
    listed_hot = [entry for entry in entries if entry["name"] in hot]
    assert listed_hot, "no hot tool is listed on this surface"
    assert all(entry["_meta"][KEY] is True for entry in listed_hot)
    others = [entry for entry in entries if entry["name"] not in hot]
    assert others, names
    assert [e["name"] for e in others if KEY in (e.get("_meta") or {})] == []
    assert _compact_bytes(listed_hot) <= BUDGET
    return listed_hot


def test_manager_builder_marks_exactly_the_listed_hot_tools(fallback_server):
    entries = fallback_server._stdio_tools_list(fallback_server.mcp._tools)["tools"]
    listed = {entry["name"] for entry in entries}
    hot = _assert_surface(entries, MANAGER_HOT)
    assert {entry["name"] for entry in hot} == MANAGER_HOT & listed


def test_worker_builder_marks_exactly_the_listed_hot_tools():
    def make(name: str):
        def tool(value: str = "") -> dict:
            """Tool body."""
            return {"value": value}

        tool.__name__ = name
        return tool

    names = [*sorted(WORKER_HOT), "aiworkhub_worker_kb_search", "aiworkhub_worker_exit_preflight"]
    tools = {name: make(name) for name in names}
    result = stdio_fastmcp._dispatch("srv", tools, "tools/list", {}, 1)
    entries = result["tools"]
    hot = _assert_surface(entries, WORKER_HOT)
    assert {entry["name"] for entry in hot} == WORKER_HOT
    # Marking adds only _meta: description, schema and annotations are untouched.
    for entry in entries:
        assert set(entry) - {"_meta"} == {"name", "description", "inputSchema", "annotations"}


def test_surfaces_do_not_leak_into_each_other():
    assert not (MANAGER_HOT & WORKER_HOT)
    entry = {"name": "aiworkhub_worker_validation_run"}
    assert KEY not in mcp_tool_metadata.with_always_load(
        dict(entry), mcp_tool_metadata.MCP_HOT_SURFACE_MANAGER
    ).get("_meta", {})


def test_helper_preserves_existing_meta_and_ignores_cold_or_unknown():
    hot = {"name": "aiworkhub_task_show", "_meta": {"other": 1}}
    out = mcp_tool_metadata.with_always_load(hot, mcp_tool_metadata.MCP_HOT_SURFACE_MANAGER)
    assert out["_meta"] == {"other": 1, KEY: True}
    cold = {"name": "aiworkhub_task_list", "_meta": {"other": 1}}
    assert mcp_tool_metadata.with_always_load(cold, mcp_tool_metadata.MCP_HOT_SURFACE_MANAGER) == {
        "name": "aiworkhub_task_list",
        "_meta": {"other": 1},
    }
    unknown = {"name": "aiworkhub_task_show"}
    assert mcp_tool_metadata.with_always_load(unknown, "nope") == {"name": "aiworkhub_task_show"}


def test_hot_set_sizes_are_pinned():
    assert len(MANAGER_HOT) == 12
    assert len(WORKER_HOT) == 4
    assert mcp_tool_metadata.MCP_ALWAYS_LOAD_BUDGET_BYTES == BUDGET
