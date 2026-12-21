"""TDQS metadata publishing: mcp_tool_metadata + _nonblocking_mcp_tool.

Covers (a) split_docstring, (b) a fresh FastMCP publishing per-parameter
descriptions, Args-free descriptions and derived ToolAnnotations through the
same wrapper shape as server._nonblocking_mcp_tool, (c) an explicit Field
description beating Args text, and (d) the live server.mcp contract for every
tool the all surface registers, read from a child that pins the surface before
importing server (non-empty, Args-free descriptions, annotations, and
aiworkhub_task_create's inputSchema matching a direct SDK registration).
"""

import asyncio
import json
import re
import typing
from functools import wraps

import pytest

from aiworkhub.mcp_tool_metadata import (
    derive_annotations,
    prepare_registration,
    split_docstring,
)


def _register_via_wrapper(fresh, fn):
    """Replicate server._nonblocking_mcp_tool.decorate for a standalone FastMCP."""
    args, kwargs, signature = prepare_registration(fn, (), {})
    register = fresh.tool(*args, **kwargs)

    @wraps(fn)
    async def adapter(*a, **kw):
        return await asyncio.to_thread(fn, *a, **kw)

    adapter.__signature__ = signature
    register(adapter)
    return fn


# --- (a) split_docstring ----------------------------------------------------


def test_split_docstring_args_and_returns():
    doc = """\
Do a thing.

Args:
    name (int): the name of the thing
        with a continuation line
    other: another parameter

Returns:
    the result
"""
    text, params = split_docstring(doc)
    assert params == {
        "name": "the name of the thing with a continuation line",
        "other": "another parameter",
    }
    assert "Args:" not in text
    assert "Returns:" in text
    assert "the result" in text


def test_split_docstring_missing_and_malformed():
    assert split_docstring("Just a summary.") == ("Just a summary.", {})
    text, params = split_docstring("Summary.\n\nArgs:\n    not an entry\n    nope\n")
    assert params == {}
    assert "Args:" not in text
    assert split_docstring(None) == ("", {})


_READ = {"readOnlyHint": True, "openWorldHint": False}
_DESTRUCTIVE = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": False,
    "openWorldHint": False,
}
_WRITE = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}


def test_derive_annotations():
    assert derive_annotations("read_tool", "READ-ONLY: foo") == _READ
    assert derive_annotations("x", "MANAGER READ: foo") == _READ
    assert derive_annotations("x", "READ: foo") == _READ
    assert derive_annotations("do_purge", "Delete.") == _DESTRUCTIVE
    assert derive_annotations("x", "DESTRUCTIVE: foo") == _DESTRUCTIVE
    assert derive_annotations("plain", "Hello.") == _WRITE
    assert derive_annotations("", "") == _WRITE


def test_derive_annotations_name_rules():
    assert derive_annotations("aiworkhub_needfix_show", "Show one.") == _READ
    assert derive_annotations("aiworkhub_task_auto_pickup_dryrun", "Preview.") == _READ
    assert derive_annotations("aiworkhub_cli_adapter_plan_readonly", "Plan.") == _READ
    assert derive_annotations("aiworkhub_claude_callback_ack", "WRITE: ack.") == _WRITE
    assert derive_annotations("aiworkhub_task_queue_request", "Append.") == _WRITE
    assert derive_annotations("aiworkhub_needfix_update", "Update.") == {**_WRITE, "idempotentHint": True}
    assert derive_annotations("aiworkhub_dispatcher_ensure_started", "Start.") == {
        **_WRITE,
        "idempotentHint": True,
    }
    # A docstring prefix beats the name rule in both directions.
    assert derive_annotations("x_purge", "READ-ONLY: preview a purge.") == _READ
    assert derive_annotations("x_list", "DESTRUCTIVE: drop the list.") == _DESTRUCTIVE
    assert derive_annotations("aiworkhub_manager_hub_mail_send", "Send.") == {
        **_WRITE,
        "openWorldHint": True,
    }
    assert derive_annotations("aiworkhub_manager_hub_mail_peers", "MANAGER WRITE: pair.")["openWorldHint"] is True
    assert derive_annotations("aiworkhub_manager_hub_mail_inbox", "MANAGER WRITE: archive.")["openWorldHint"] is False
    # NF-2026-02841: the exchange client tools reach the LAN exchange server.
    for name in _EXCHANGE_TOOLS:
        assert derive_annotations(name, "MANAGER WRITE: exchange.") == {**_WRITE, "openWorldHint": True}


_EXCHANGE_TOOLS = (
    "aiworkhub_manager_exchange_push",
    "aiworkhub_manager_exchange_pull",
    "aiworkhub_manager_exchange_confirm",
)


# --- (b) fresh FastMCP publishes descriptions and annotations ----------------


def test_fresh_fastmcp_publishes_metadata():
    pytest.importorskip("mcp")
    from mcp.server.fastmcp import FastMCP

    def read_tool(query: str, limit: int = 10) -> str:
        """READ-ONLY: search the index.

        Args:
            query: the search query text
            limit (int): maximum results, with a
                wrapped continuation
        """
        return "ok"

    def do_purge(target: str) -> str:
        """Delete a record.

        Args:
            target: what to delete
        """
        return "ok"

    fresh = FastMCP("t")
    for fn in (read_tool, do_purge):
        _register_via_wrapper(fresh, fn)

    tools = {t.name: t for t in asyncio.run(fresh.list_tools())}

    read = tools["read_tool"]
    assert read.inputSchema["properties"]["query"]["description"] == "the search query text"
    assert (
        read.inputSchema["properties"]["limit"]["description"]
        == "maximum results, with a wrapped continuation"
    )
    assert "Args:" not in read.description
    assert "search the index" in read.description
    assert read.annotations.model_dump(exclude_none=True) == _READ

    purge = tools["do_purge"]
    assert purge.inputSchema["properties"]["target"]["description"] == "what to delete"
    assert purge.annotations.model_dump(exclude_none=True) == _DESTRUCTIVE


# --- (c) explicit Field description beats Args text --------------------------


def test_explicit_field_description_beats_args():
    pytest.importorskip("mcp")
    from typing import Annotated

    from mcp.server.fastmcp import FastMCP
    from pydantic import Field

    def explicit_tool(
        name: Annotated[str, Field(description="explicit description")],
        limit: int = 5,
    ) -> str:
        """Do a thing.

        Args:
            name: args-level description
            limit: limit description
        """
        return "ok"

    fresh = FastMCP("t")
    _register_via_wrapper(fresh, explicit_tool)
    tools = {t.name: t for t in asyncio.run(fresh.list_tools())}
    tool = tools["explicit_tool"]
    assert tool.inputSchema["properties"]["name"]["description"] == "explicit description"
    assert tool.inputSchema["properties"]["limit"]["description"] == "limit description"


# --- (d) live server.mcp contract --------------------------------------------


_DOCSTRING_PENDING: frozenset[str] = frozenset()  # shrink only; every published tool documents itself
_USAGE_GUIDANCE = re.compile(
    r"\b(use (this|it )?(when|for|to|before|after|instead)|instead of|prefer|rather than"
    r"|do not (call|use)|only when|when you need|aiworkhub_\w+|needfix_\w+|roadmap_\w+)",
    re.I,
)
_USAGE_GUIDED = frozenset(
    {
        "aiworkhub_quality_profile",
        "aiworkhub_suite_profile",
        "aiworkhub_quality_run_checks",
        "aiworkhub_session_token_profile",
        "aiworkhub_environment_preflight",
        "aiworkhub_doctor_diagnose",
        "aiworkhub_task_health",
        "aiworkhub_dispatcher_health",
        "aiworkhub_source_graph_health",
    }
)
_USAGE_GUIDANCE_MISSING_MAX = 132  # shrink only (NF-2026-01881); a family card lowers it

# Registration keeps only the tools the surface active at import can call, so setting
# AIWORKHUB_MCP_SURFACE after ``from aiworkhub import server`` cannot widen this process's
# registry. nf01642's SDK child pins all before that import; sharing it keeps one
# definition of the child.
from test_stdio_tools_list_parity_nf01642 import _SDK_BODY, _run_child  # noqa: E402


@pytest.fixture(scope="module")
def all_surface_tools() -> dict:
    """Name -> description, inputSchema and annotations of every tool the all surface registers."""
    pytest.importorskip("mcp")
    from aiworkhub import server

    tools = {entry["name"]: entry for entry in _run_child("sdk", _SDK_BODY)}
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv(server.MCP_SURFACE_ENV, raising=False)
        manager = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
    # all lists every tool the child registered: more than this process's default manager surface.
    assert len(tools) > len(manager), (len(tools), len(manager))
    return tools


def test_server_tools_publish_args_free_descriptions_and_match_sdk(all_surface_tools):
    from mcp.server.fastmcp import FastMCP

    from aiworkhub import server

    tools = all_surface_tools
    assert {
        name for name, tool in tools.items() if not tool["description"].strip()
    } <= _DOCSTRING_PENDING

    for name, tool in tools.items():
        for line in tool["description"].splitlines():
            assert line.strip() != "Args:", f"{name}: description keeps an Args: line"

    direct = FastMCP("direct")
    direct.tool()(server.aiworkhub_task_create)
    direct_tools = {t.name: t for t in asyncio.run(direct.list_tools())}
    # The child's schema crossed JSON; compare the direct one in the same form.
    assert tools["aiworkhub_task_create"]["inputSchema"] == json.loads(
        json.dumps(direct_tools["aiworkhub_task_create"].inputSchema)
    )


def test_every_server_tool_publishes_annotations_with_read_only_hint(all_surface_tools):
    tools = all_surface_tools
    missing = sorted(
        name
        for name, tool in tools.items()
        if tool["annotations"] is None or tool["annotations"].get("readOnlyHint") is None
    )
    assert not missing, missing[:10]

    def hints(name):
        return tools[name]["annotations"]

    assert hints("aiworkhub_needfix_show")["readOnlyHint"] is True
    assert hints("aiworkhub_roadmap_list")["readOnlyHint"] is True
    assert hints("aiworkhub_needfix_purge") == _DESTRUCTIVE
    # NF-2026-00964: a rename alias publishes its canonical tool's hints.
    for old in ("needfix_show", "roadmap_list", "needfix_purge"):
        assert hints(old) == hints(f"aiworkhub_{old}"), old
    create = hints("aiworkhub_task_create")
    assert create["readOnlyHint"] is False and create["destructiveHint"] is False
    assert hints("aiworkhub_claude_callback_ack")["readOnlyHint"] is False
    assert hints("aiworkhub_manager_hub_mail_send")["openWorldHint"] is True
    assert hints("aiworkhub_task_list")["openWorldHint"] is False
    # NF-2026-02841: the exchange client tools write (pull fills the inbox) and reach another machine.
    for name in _EXCHANGE_TOOLS:
        assert hints(name) == {**_WRITE, "openWorldHint": True}, name
        assert _USAGE_GUIDANCE.search(tools[name]["description"].replace(name, "")), name


def test_tool_descriptions_give_usage_guidance(all_surface_tools):
    tools = all_surface_tools
    assert _USAGE_GUIDED <= set(tools), sorted(_USAGE_GUIDED - set(tools))
    for name in sorted(_USAGE_GUIDED):
        text = tools[name]["description"].replace(name, "")
        assert _USAGE_GUIDANCE.search(text), f"{name}: description names no usage guidance"
    missing = [
        name
        for name, tool in tools.items()
        if not _USAGE_GUIDANCE.search(tool["description"].replace(name, ""))
    ]
    assert len(missing) <= _USAGE_GUIDANCE_MISSING_MAX, (len(missing), _USAGE_GUIDANCE_MISSING_MAX)


def test_string_annotation_registers_without_forward_ref_error():
    pytest.importorskip("mcp")
    from mcp.server.fastmcp import FastMCP

    def string_annotated(mode: 'typing.Literal["a", "b"]') -> str:
        """Pick a mode."""
        return mode

    fresh = FastMCP("t")
    _register_via_wrapper(fresh, string_annotated)
    tools = {t.name: t for t in asyncio.run(fresh.list_tools())}
    assert "string_annotated" in tools


def test_string_annotation_with_args_publishes_description():
    pytest.importorskip("mcp")
    from mcp.server.fastmcp import FastMCP

    def documented_string_annotated(mode: 'typing.Literal["a", "b"]') -> str:
        """Pick a mode.

        Args:
            mode: which mode to use
        """
        return mode

    fresh = FastMCP("t")
    _register_via_wrapper(fresh, documented_string_annotated)
    tools = {t.name: t for t in asyncio.run(fresh.list_tools())}
    tool = tools["documented_string_annotated"]
    assert tool.inputSchema["properties"]["mode"]["description"] == "which mode to use"
