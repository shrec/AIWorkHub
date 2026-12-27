"""NF-2026-03257: a launch is answered with its own reply, never an MCP task.

A client that declared ``io.modelcontextprotocol/tasks`` used to get a
CreateTaskResult for ``aiworkhub_agent_launch_task`` (and a launching
``aiworkhub_needfix_convert``): its own completion notification woke the
manager a second time and the wrapped reply hid request_id, state and merge
warnings. Both stdio dispatchers now return the ordinary tool result to every
client, and ``tasks/*`` is an ordinary method_not_found.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

_TESTS = Path(__file__).resolve().parent
for _path in (_TESTS.parent / "src", _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from aiworkhub import mcp_stateless  # noqa: E402

import test_mcp_stateless_2026_07_28_nf00973 as nf00973  # noqa: E402
from test_mcp_stateless_2026_07_28_nf00973 import dispatcher, fallback_server  # noqa: E402,F401

_meta = nf00973._meta

_CONVERT = "aiworkhub_needfix_convert"
_LAUNCH_PAYLOAD = {"ok": True, "request_id": "req-9", "state": "starting", "warnings": ["merge_risk"]}


class _ConvertLauncher(nf00973.FakeLauncher):
    def __init__(self, reply: dict[str, Any]) -> None:
        super().__init__()
        self.reply = reply

    def tools(self) -> dict[str, Any]:
        tools = super().tools()

        def aiworkhub_needfix_convert(needfix_id: str, launch: bool = False) -> dict:
            """Convert one NeedFix."""
            return dict(self.reply)

        tools[_CONVERT] = aiworkhub_needfix_convert
        return tools


def _payload(result: dict[str, Any]) -> dict[str, Any]:
    return json.loads(result["content"][0]["text"])


@pytest.mark.parametrize("declared", [True, False])
def test_launch_returns_the_ordinary_tool_result(dispatcher, declared):
    launcher = nf00973.FakeLauncher()
    result = dispatcher(
        launcher.tools(), "tools/call", nf00973._launch_params(_meta(tasks=declared))
    )
    assert result["resultType"] == "complete"
    assert "taskId" not in result and "status" not in result
    assert _payload(result) == {
        "ok": True,
        "request_id": "req-1",
        "task_id": "T-1",
        "state": "starting",
    }
    assert launcher.launches == ["T-1"]


@pytest.mark.parametrize("declared", [True, False])
def test_launching_convert_returns_the_ordinary_tool_result(dispatcher, declared):
    reply = {"ok": True, "committed": True, "task_id": "T-9", "launch": _LAUNCH_PAYLOAD}
    tools = _ConvertLauncher(reply).tools()
    result = dispatcher(
        tools,
        "tools/call",
        {
            "name": _CONVERT,
            "arguments": {"needfix_id": "NF-1", "launch": True},
            "_meta": _meta(tasks=declared),
        },
    )
    assert result["resultType"] == "complete"
    assert "taskId" not in result
    assert _payload(result) == reply


def test_discover_does_not_advertise_the_tasks_extension(dispatcher):
    result = dispatcher(nf00973.FakeLauncher().tools(), "server/discover", {"_meta": _meta(tasks=True)})
    assert "extensions" not in result["capabilities"]


@pytest.mark.parametrize("method", ["tasks/get", "tasks/cancel", "tasks/update"])
def test_tasks_methods_are_method_not_found_for_a_declaring_client(dispatcher, method):
    with pytest.raises(dispatcher.error_type) as caught:
        dispatcher(
            nf00973.FakeLauncher().tools(),
            method,
            {"taskId": "req-1", "_meta": _meta(tasks=True)},
        )
    assert caught.value.code == mcp_stateless.METHOD_NOT_FOUND


def test_the_wrapping_and_its_poll_helpers_are_gone(fallback_server):
    for name in (
        "TASKS_EXTENSION",
        "TASK_TTL_MS",
        "TASK_POLL_INTERVAL_MS",
        "TASK_TOOLS",
        "declares_tasks",
        "tasks_supported",
        "task_status_for",
        "_created_task",
        "_launch_as_task",
        "_tasks_method",
        "_tasks_get",
    ):
        assert not hasattr(mcp_stateless, name), name
    for name in ("_task_poll_state", "_task_poll_status"):
        assert not hasattr(fallback_server, name), name
