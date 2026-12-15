"""NF-2026-02701: an MCP tasks/get poll is a cheap state-only read.

A polling server spent 93.8% of its samples in tasks/get -> the brief
aiworkhub_agent_task_status (reviewer-lens state 91.3%, latest-events
projection rebuild 54.3%). A non-terminal poll now reads a private
state-only reader (server._task_poll_status); the status tool's detail
vocabulary is unchanged, and the full brief reply is built only for a
terminal status.
A launching aiworkhub_needfix_convert is task-wrapped like the direct launch,
and resources/list carries the 2026-07-28 cache hints.
"""

from __future__ import annotations

import json
import sys
import typing
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

_TESTS = Path(__file__).resolve().parent
for _path in (_TESTS.parent / "src", _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from aiworkhub import manager_card_amend, mcp_stateless, quality_evidence  # noqa: E402
from aiworkhub import process_launcher_accept_review as accept_review  # noqa: E402

import test_mcp_stateless_2026_07_28_nf00973 as nf00973  # noqa: E402
from test_mcp_stateless_2026_07_28_nf00973 import dispatcher, fallback_server  # noqa: E402,F401

_meta = nf00973._meta


class _Manager:
    """A process manager whose status() is canned; counts projection reads.

    ``_latest_by_request`` stands in for the latest-events projection rebuild,
    which the profile reached only under reviewer_evidence (69.2% inside 88.5%).
    """

    def __init__(self) -> None:
        self.repo = None  # reviewer_evidence reads it; bound rows are stubbed
        self.state = "running"
        self.card_status = "processing"
        self.latest_by_request_calls = 0

    def status(self, request_id: str) -> dict[str, Any]:
        if request_id != "req-1":
            return {"ok": False, "request_id": request_id, "state": "not_found"}
        card = {
            "task_id": "T-1",
            "status": self.card_status,
            "launch_request_id": request_id,
            "objective": "x" * 64,
        }
        return {
            "ok": True,
            "request_id": request_id,
            "task_id": "T-1",
            "state": self.state,
            "process_alive": self.state == "running",
            "task_card": card,
            "latest_event": {"request_id": request_id, "state": self.state},
        }

    def _latest_by_request(self) -> dict[str, Any]:
        self.latest_by_request_calls += 1
        return {}


@pytest.fixture()
def polled(fallback_server, monkeypatch):
    """The real server status tool behind tasks/get, with every costly step spied.

    The real review-state chain runs into the fake manager (one required lens,
    no bound reviewer rows), so a terminal poll proves the spies can fire.
    """

    server = fallback_server
    manager = _Manager()
    calls: Counter[str] = Counter()
    monkeypatch.setattr(server.process_launcher, "default_manager", lambda: manager)

    def spy(name: str, real: Any) -> Any:
        def counted(*args: Any, **kwargs: Any) -> Any:
            calls[name] += 1
            return real(*args, **kwargs)

        return counted

    monkeypatch.setattr(
        quality_evidence,
        "resolve_risk_profile",
        lambda *_a, **_k: {"required_reviewer_lenses": ["correctness"]},
    )
    monkeypatch.setattr(accept_review, "bound_reviewer_rows", lambda *_a, **_k: [])
    monkeypatch.setattr(server, "_card_review_state", spy("review_state", server._card_review_state))
    monkeypatch.setattr(
        manager_card_amend,
        "review_state_fields",
        spy("review_state_fields", manager_card_amend.review_state_fields),
    )
    monkeypatch.setattr(
        manager_card_amend,
        "required_reviewer_lens_states",
        spy("lens_states", manager_card_amend.required_reviewer_lens_states),
    )
    monkeypatch.setattr(
        accept_review, "reviewer_evidence", spy("reviewer_evidence", accept_review.reviewer_evidence)
    )
    monkeypatch.setattr(server.core, "summarize_evidence", spy("evidence_fold", server.core.summarize_evidence))
    monkeypatch.setattr(
        server.mcp_summary_folds,
        "brief_status_reply",
        spy("brief_reply", server.mcp_summary_folds.brief_status_reply),
    )
    tools = {
        name: getattr(server, name)
        for name in mcp_stateless.TASK_TOOLS
    }

    def call(method: str, params: dict[str, Any]) -> Any:
        return server._stdio_dispatch("srv", tools, method, params, "", 1)

    return call, manager, calls


def _poll(call: Any) -> dict[str, Any]:
    return call("tasks/get", {"taskId": "req-1", "_meta": _meta(tasks=True)})


def test_status_tool_schema_keeps_its_frozen_detail_vocabulary(fallback_server):
    # The poll is a private server reader: a "state" detail on the tool would
    # change its frozen MCP input-schema fingerprint (mcp_stdio_client_smoke).
    hints = typing.get_type_hints(fallback_server.aiworkhub_agent_task_status)
    assert typing.get_args(hints["detail"]) == ("brief", "summary", "evidence", "full")
    assert not hasattr(mcp_stateless, "TASK_POLL_DETAIL")
    refused = fallback_server.aiworkhub_agent_task_status("req-1", detail="state")
    assert refused.get("ok") is False


def test_non_terminal_poll_skips_review_state_projection_and_folds(polled):
    call, manager, calls = polled
    for _ in range(3):
        result = _poll(call)
        assert result["status"] == "working"
        assert result["statusMessage"] == "running"
        assert "result" not in result and "error" not in result
    assert calls["review_state"] == 0
    assert calls["review_state_fields"] == 0
    assert calls["lens_states"] == 0
    assert calls["reviewer_evidence"] == 0
    assert calls["evidence_fold"] == 0
    assert calls["brief_reply"] == 0
    assert manager.latest_by_request_calls == 0


def test_cancelled_poll_stays_state_only(polled):
    call, manager, calls = polled
    manager.state = "cancelled"
    assert _poll(call)["status"] == "cancelled"
    assert calls["review_state"] == 0 and calls["brief_reply"] == 0
    assert manager.latest_by_request_calls == 0


def test_card_fallback_reads_the_state_only_card_status(fallback_server, monkeypatch):
    manager = _Manager()
    monkeypatch.setattr(fallback_server.process_launcher, "default_manager", lambda: manager)
    manager.state = ""
    reply = fallback_server._task_poll_status("req-1")
    assert reply["task_card"] == {"status": "processing"}
    assert "latest_event" not in reply and "objective" not in json.dumps(reply)
    assert mcp_stateless.task_status_for(reply) == "working"
    manager.card_status = "done"
    reply = fallback_server._task_poll_status("req-1")
    assert mcp_stateless.task_status_for(reply) == "completed"
    unknown = fallback_server._task_poll_status("req-404")
    assert unknown == {"ok": False, "request_id": "req-404", "state": "not_found"}


def _assert_review_chain_ran(calls: Counter[str], manager: _Manager) -> None:
    """Positive control: the spies the non-terminal poll leaves at 0 do fire."""

    assert calls["review_state"] == 1
    assert calls["review_state_fields"] == 1
    assert calls["lens_states"] == 1
    assert calls["reviewer_evidence"] == 1
    assert calls["brief_reply"] == 1
    assert manager.latest_by_request_calls == 1


def test_terminal_completion_still_returns_the_full_reply(polled):
    call, manager, calls = polled
    manager.state = "review_ready"
    manager.card_status = "review"
    done = _poll(call)
    assert done["status"] == "completed"
    assert done["result"]["resultType"] == "complete"
    payload = json.loads(done["result"]["content"][0]["text"])
    assert payload["state"] == "review_ready"
    assert payload["detail"] == "brief"
    assert "reject_count" in payload
    assert [lens["lens"] for lens in payload["required_reviewer_lenses"]] == ["correctness"]
    _assert_review_chain_ran(calls, manager)


def test_terminal_failure_carries_the_full_reply_as_error_data(polled):
    call, manager, calls = polled
    manager.state = "worker_failed"
    failed = _poll(call)
    assert failed["status"] == "failed"
    assert failed["error"]["data"]["state"] == "worker_failed"
    assert failed["error"]["data"]["detail"] == "brief"
    _assert_review_chain_ran(calls, manager)


def test_unknown_task_poll_is_still_invalid_params(polled, fallback_server):
    call, _manager, _calls = polled
    with pytest.raises(fallback_server._StdioProtocolError) as caught:
        call("tasks/get", {"taskId": "req-404", "_meta": _meta(tasks=True)})
    assert caught.value.code == mcp_stateless.INVALID_PARAMS


def test_tasks_get_reads_the_poll_first_and_the_status_tool_only_when_terminal():
    polled_ids: list[str] = []
    asked: list[dict[str, Any]] = []
    states = iter(["running", "cancelled", "accepted"])

    def task_poll(request_id: str) -> dict[str, Any]:
        polled_ids.append(request_id)
        return {"ok": True, "request_id": request_id, "state": next(states)}

    def legacy(method: str, params: dict[str, Any]) -> Any:
        asked.append(dict(params["arguments"]))
        return {"content": [{"type": "text", "text": json.dumps({"ok": True, "state": "accepted"})}]}

    error = nf00973.stdio_fastmcp.ProtocolError
    assert mcp_stateless._tasks_get("req-1", legacy, error, task_poll)["status"] == "working"
    assert mcp_stateless._tasks_get("req-1", legacy, error, task_poll)["status"] == "cancelled"
    assert asked == []  # a non-terminal poll never calls the status tool
    done = mcp_stateless._tasks_get("req-1", legacy, error, task_poll)
    assert done["status"] == "completed"
    assert polled_ids == ["req-1", "req-1", "req-1"]
    assert asked == [{"request_id": "req-1"}]  # the default (brief) reply, once


def test_without_a_poll_reader_tasks_get_reads_the_status_tool_once():
    asked: list[dict[str, Any]] = []

    def legacy(method: str, params: dict[str, Any]) -> Any:
        asked.append(dict(params["arguments"]))
        return {"content": [{"type": "text", "text": json.dumps({"ok": True, "state": "accepted"})}]}

    done = mcp_stateless._tasks_get("req-1", legacy, nf00973.stdio_fastmcp.ProtocolError)
    assert done["status"] == "completed"
    assert asked == [{"request_id": "req-1"}]


@pytest.mark.parametrize(
    "task_poll, reason",
    [
        (lambda _rid: (_ for _ in ()).throw(OSError("ledger")), "task_status_unreadable:OSError"),
        (lambda _rid: ["not", "an", "object"], "task_status_unreadable:non_object_poll"),
    ],
)
def test_unreadable_poll_fails_closed(task_poll, reason):
    def legacy(method: str, params: dict[str, Any]) -> Any:
        raise AssertionError("an unreadable poll must not fall back to the status tool")

    with pytest.raises(nf00973.stdio_fastmcp.ProtocolError) as caught:
        mcp_stateless._tasks_get("req-1", legacy, nf00973.stdio_fastmcp.ProtocolError, task_poll)
    assert caught.value.code == mcp_stateless.INTERNAL_ERROR
    assert caught.value.message == reason


def test_server_uses_its_poll_reader_only_for_its_own_status_tool(fallback_server, monkeypatch):
    seen: list[Any] = []
    real = mcp_stateless.dispatch

    def recording(**kwargs: Any) -> Any:
        seen.append(kwargs.get("task_poll"))
        return real(**kwargs)

    monkeypatch.setattr(fallback_server._stdio_stateless, "dispatch", recording)
    own = {name: getattr(fallback_server, name) for name in mcp_stateless.TASK_TOOLS}
    # The registry the stdio server is started with (FastMCP.run -> self._tools).
    registry = fallback_server.mcp._tools
    assert registry[mcp_stateless.TASK_STATUS_TOOL] is fallback_server.aiworkhub_agent_task_status
    fake = nf00973.FakeLauncher().tools()
    for tools in (own, registry, fake):
        fallback_server._stdio_dispatch("srv", tools, "resources/list", {"_meta": _meta()}, "", 1)
    poll = fallback_server._task_poll_status
    assert seen == [poll, poll, None]


def test_poll_interval_reflects_worker_runtime():
    assert mcp_stateless.TASK_POLL_INTERVAL_MS >= 30_000


class _ConvertLauncher(nf00973.FakeLauncher):
    def __init__(self) -> None:
        super().__init__()
        self.convert_reply: dict[str, Any] = {}

    def tools(self) -> dict[str, Any]:
        tools = super().tools()

        def aiworkhub_needfix_convert(needfix_id: str, launch: bool = False) -> dict:
            """Convert one NeedFix."""
            return dict(self.convert_reply)

        tools[mcp_stateless.TASK_CONVERT_TOOL] = aiworkhub_needfix_convert
        return tools


def _convert(dispatcher: Any, tools: dict[str, Any], meta: dict[str, Any], launch: bool = True) -> Any:
    return dispatcher(
        tools,
        "tools/call",
        {
            "name": mcp_stateless.TASK_CONVERT_TOOL,
            "arguments": {"needfix_id": "NF-1", "launch": launch},
            "_meta": meta,
        },
    )


def test_launching_convert_is_task_wrapped_only_with_the_extension(dispatcher):
    launcher = _ConvertLauncher()
    tools = launcher.tools()
    launched = {"ok": True, "committed": True, "task_id": "T-9",
                "launch": {"ok": True, "request_id": "req-9", "state": "starting"}}
    launcher.convert_reply = launched
    created = _convert(dispatcher, tools, _meta(tasks=True))
    assert created["resultType"] == "task"
    assert created["taskId"] == "req-9"
    assert created["status"] == "working"
    assert created["statusMessage"] == "starting"
    assert created["pollIntervalMs"] == mcp_stateless.TASK_POLL_INTERVAL_MS
    assert "content" not in created

    plain = _convert(dispatcher, tools, _meta(tasks=False))
    assert plain["resultType"] == "complete"
    assert json.loads(plain["content"][0]["text"]) == launched


@pytest.mark.parametrize(
    "reply",
    [
        {"ok": True, "committed": False, "launch": {"ok": False, "skipped": "not_committed"}},
        {"ok": False, "committed": False, "error": "refused"},
        {"ok": True, "committed": True, "launch": {"ok": False, "error": "launch_exception"}},
        {"ok": True, "committed": True, "launch": {"ok": True, "request_id": ""}},
        {"ok": True, "committed": True},
    ],
)
def test_non_launching_convert_returns_the_plain_result(dispatcher, reply):
    launcher = _ConvertLauncher()
    launcher.convert_reply = reply
    result = _convert(dispatcher, launcher.tools(), _meta(tasks=True))
    assert result["resultType"] == "complete"
    assert "taskId" not in result
    assert json.loads(result["content"][0]["text"]) == reply


def test_convert_without_launch_argument_is_never_a_task(dispatcher):
    launcher = _ConvertLauncher()
    launcher.convert_reply = {"ok": True, "launch": {"ok": True, "request_id": "req-9"}}
    result = _convert(dispatcher, launcher.tools(), _meta(tasks=True), launch=False)
    assert result["resultType"] == "complete" and "taskId" not in result


def test_resources_list_carries_cache_hints(dispatcher):
    result = dispatcher(nf00973.FakeLauncher().tools(), "resources/list", {"_meta": _meta()})
    assert result["resources"] == []
    assert result["ttlMs"] == mcp_stateless.RESOURCES_LIST_TTL_MS > 0
    assert result["cacheScope"] == "private"
    legacy = dispatcher(nf00973.FakeLauncher().tools(), "resources/list", {})
    assert "ttlMs" not in legacy and "cacheScope" not in legacy
