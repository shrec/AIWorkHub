"""NF-2026-03148: the accept/reject tool descriptions stay small.

A host reloads both schemas after every context compaction, so the published
description plus the input schema of each tool is pinned. Before the shortening
the sums were 13242 (accept_review) and 14507 (task_reject_review); the
ceilings below are the reached size rounded up to the next 250.
"""

from __future__ import annotations

import asyncio
import json

import pytest

# tool name -> ceiling for len(description) + len(json.dumps(inputSchema))
SIZE_CEILINGS: dict[str, int] = {
    "aiworkhub_agent_accept_review": 7250,  # reached 7228; 55% of 13242 is 7283
    "aiworkhub_task_reject_review": 7500,  # reached ~7260; 55% of 14507 is 7979
}


def _published_sizes() -> dict[str, int]:
    pytest.importorskip("mcp")
    from aiworkhub import server

    with pytest.MonkeyPatch.context() as patch:
        patch.delenv(server.MCP_SURFACE_ENV, raising=False)
        tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    return {
        name: len(tools[name].description or "") + len(json.dumps(tools[name].inputSchema))
        for name in SIZE_CEILINGS
    }


@pytest.mark.parametrize("name", sorted(SIZE_CEILINGS))
def test_published_description_and_schema_stay_under_the_ceiling(name: str) -> None:
    size = _published_sizes()[name]
    assert size <= SIZE_CEILINGS[name], (name, size, SIZE_CEILINGS[name])


@pytest.mark.parametrize("name", sorted(SIZE_CEILINGS))
def test_every_parameter_keeps_a_description(name: str) -> None:
    pytest.importorskip("mcp")
    from aiworkhub import server

    with pytest.MonkeyPatch.context() as patch:
        patch.delenv(server.MCP_SURFACE_ENV, raising=False)
        tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    for param, spec in tools[name].inputSchema["properties"].items():
        assert str(spec.get("description", "")).strip(), (name, param)
