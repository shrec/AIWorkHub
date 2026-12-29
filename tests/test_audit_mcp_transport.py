"""Audit of the code every MCP call passes through (AUDIT_MCP_TRANSPORT_20261229).

Each ``xfail(strict=True, raises=...)`` test proves one defect in production code
that stays unchanged: it asserts the CORRECT behaviour through a function the
production transports call. Beside each one a plain passing control test uses the
same setup with a neighbouring input that already works. Remove the xfail marker
when the defect is fixed; strict mode then fails until it is removed.

Production callers: ``server.main()`` -> ``mcp.run()`` ->
``_run_stdio_fallback_server`` (the stdlib backend production runs), and every
worker MCP server -> ``FallbackFastMCP.run()`` -> ``stdio_fastmcp._run``.
"""

from __future__ import annotations

import io
import json
import sys
import types
from pathlib import Path
from typing import Any, Callable

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from aiworkhub import stdio_fastmcp  # noqa: E402

LONE_SURROGATE = "\ud800"
HOSTILE_DEPTH = 200_000


@pytest.fixture()
def stdlib_server(monkeypatch):
    """Import ``aiworkhub.server`` on its bounded stdlib MCP backend (production's)."""

    monkeypatch.setenv("AIWORKHUB_MCP_STDIO_BACKEND", "stdlib")
    monkeypatch.setenv("AIWORKHUB_MCP_SURFACE", "all")
    package = sys.modules.get("aiworkhub")
    saved_module = sys.modules.pop("aiworkhub.server", None)
    sentinel = object()
    saved_attr = package.__dict__.pop("server", sentinel) if package is not None else sentinel
    from aiworkhub import server as server_module

    # The tools below are test doubles; the surface table does not know their names.
    monkeypatch.setattr(server_module, "mcp_tool_callable", lambda name, surface=None: True)
    yield server_module

    sys.modules.pop("aiworkhub.server", None)
    if saved_module is not None:
        sys.modules["aiworkhub.server"] = saved_module
    if package is not None:
        if saved_attr is sentinel:
            package.__dict__.pop("server", None)
        else:
            package.__dict__["server"] = saved_attr


def _request(request_id: int, method: str, params: dict[str, Any] | None = None) -> bytes:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return json.dumps(message).encode("utf-8") + b"\n"


def _echo_call(request_id: int, text: str) -> bytes:
    params = {"name": "echo", "arguments": {"text": text}}
    return _request(request_id, "tools/call", params)


def _serve(
    run: Callable[[], None], monkeypatch: pytest.MonkeyPatch, raw: bytes
) -> list[dict[str, Any]]:
    """Feed ``raw`` to a stdio loop through byte buffers and return every reply."""

    stdout = io.BytesIO()
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(raw)))
    monkeypatch.setattr(sys, "stdout", types.SimpleNamespace(buffer=stdout))
    run()
    return [json.loads(line) for line in stdout.getvalue().splitlines()]


def _by_id(replies: list[dict[str, Any]]) -> dict[Any, dict[str, Any]]:
    return {reply.get("id"): reply for reply in replies if reply.get("id") is not None}


def _echo(text: str) -> dict[str, Any]:
    """Return the text a client sent (shape of every status/echo style tool)."""
    return {"ok": True, "text": text}


def _worker_loop(monkeypatch: pytest.MonkeyPatch, raw: bytes, tools: dict[str, Any]):
    return _serve(lambda: stdio_fastmcp._run("srv", tools), monkeypatch, raw)


def _server_loop(
    server: Any, monkeypatch: pytest.MonkeyPatch, raw: bytes, tools: dict[str, Any]
):
    return _serve(lambda: server._run_stdio_fallback_server("srv", tools), monkeypatch, raw)


# --- 1. server.py: a reply that cannot be encoded is lost, the call already ran ---------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT high src/aiworkhub/server.py:607-617,729 a tool reply holding a lone "
        "surrogate (client sent the JSON escape \\ud800 and the tool echoed it) makes "
        "_stdio_write_message raise UnicodeEncodeError inside dispatch_request, which "
        "runs in an executor future: nothing catches it, so the client never gets any "
        "answer for that id although the tool already changed state; production caller "
        "server.main -> mcp.run -> _run_stdio_fallback_server (any tools/call)"
    ),
)
def test_stdlib_server_answers_a_reply_that_cannot_be_utf8_encoded(
    stdlib_server, monkeypatch
) -> None:
    raw = _echo_call(1, LONE_SURROGATE) + _request(2, "ping")
    ids = _by_id(_server_loop(stdlib_server, monkeypatch, raw, {"echo": _echo}))
    assert 2 in ids  # the neighbouring request is served
    assert 1 in ids, f"no reply for id 1; replies were {sorted(ids)}"


def test_stdlib_server_answers_the_same_call_with_encodable_text(
    stdlib_server, monkeypatch
) -> None:
    raw = _echo_call(1, "ok") + _request(2, "ping")
    ids = _by_id(_server_loop(stdlib_server, monkeypatch, raw, {"echo": _echo}))
    assert "result" in ids[1] and "result" in ids[2]


# --- 2. server.py: one hostile line ends the whole server ------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=RecursionError,
    reason=(
        "AUDIT medium src/aiworkhub/server.py:772-779 json.loads on a deeply nested line "
        "raises RecursionError, which only (UnicodeDecodeError, JSONDecodeError) are "
        "caught for: the read loop dies, the executor shuts down and every later request "
        "of the session goes unanswered; production caller server.main -> mcp.run -> "
        "_run_stdio_fallback_server reading the client's stdin"
    ),
)
def test_stdlib_server_survives_a_deeply_nested_line(stdlib_server, monkeypatch) -> None:
    raw = b"[" * HOSTILE_DEPTH + b"\n" + _request(2, "ping")
    ids = _by_id(_server_loop(stdlib_server, monkeypatch, raw, {"echo": _echo}))
    assert 2 in ids


def test_stdlib_server_survives_a_shallow_malformed_line(stdlib_server, monkeypatch) -> None:
    raw = b"[[[\n" + _request(2, "ping")
    replies = _server_loop(stdlib_server, monkeypatch, raw, {"echo": _echo})
    assert {"code": -32700, "message": "parse_error"} in [r.get("error") for r in replies]
    assert 2 in _by_id(replies)


# --- 3. stdio_fastmcp.py: the same hostile line ends every worker MCP server -----------


@pytest.mark.xfail(
    strict=True,
    raises=RecursionError,
    reason=(
        "AUDIT medium src/aiworkhub/stdio_fastmcp.py:463-469 json.loads on a deeply "
        "nested line raises RecursionError, outside the (UnicodeDecodeError, "
        "JSONDecodeError, ValueError) guard: _run exits and the worker loses its MCP "
        "tools mid-run; production caller FallbackFastMCP.run of every worker MCP server"
    ),
)
def test_worker_loop_survives_a_deeply_nested_line(monkeypatch) -> None:
    raw = b"[" * HOSTILE_DEPTH + b"\n" + _request(2, "ping")
    assert 2 in _by_id(_worker_loop(monkeypatch, raw, {"echo": _echo}))


def test_worker_loop_survives_a_shallow_malformed_line(monkeypatch) -> None:
    raw = b"[[[\n" + _request(2, "ping")
    replies = _worker_loop(monkeypatch, raw, {"echo": _echo})
    assert {"code": -32700, "message": "parse_error"} in [r.get("error") for r in replies]
    assert 2 in _by_id(replies)


# --- 4. stdio_fastmcp.py: a succeeded tool is reported as an internal error -----------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/stdio_fastmcp.py:425-427,484-495 a worker tool result "
        "holding a lone surrogate (JSON escape \\ud800 echoed back) fails .encode('utf-8') "
        "in _write; _run then answers internal_error:UnicodeEncodeError for a call that "
        "already ran and changed state, so the worker retries it; production caller "
        "FallbackFastMCP.run of the worker MCP server (semantic_edit_apply and others)"
    ),
)
def test_worker_loop_reports_a_succeeded_tool_as_success(monkeypatch) -> None:
    reply = _by_id(_worker_loop(monkeypatch, _echo_call(1, LONE_SURROGATE), {"echo": _echo}))[1]
    assert "result" in reply, f"succeeded call answered {reply.get('error')}"


def test_worker_loop_reports_the_same_call_with_encodable_text(monkeypatch) -> None:
    reply = _by_id(_worker_loop(monkeypatch, _echo_call(1, "ok"), {"echo": _echo}))[1]
    assert "result" in reply and reply["result"].get("isError") is not True


# --- 5. stdio_fastmcp.py: a falsy non-object "arguments" runs the tool -----------------


def _counting_tools() -> tuple[dict[str, Any], list[int]]:
    calls: list[int] = []

    def bump(step: int = 1) -> dict[str, Any]:
        """Count one call with its default argument."""
        calls.append(step)
        return {"ok": True}

    return {"bump": bump}, calls


def _dispatch_bump(arguments: Any) -> tuple[Any, stdio_fastmcp.ProtocolError | None, list[int]]:
    tools, calls = _counting_tools()
    params = {"name": "bump", "arguments": arguments}
    try:
        return stdio_fastmcp._dispatch("srv", tools, "tools/call", params, 1), None, calls
    except stdio_fastmcp.ProtocolError as exc:
        return None, exc, calls


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/stdio_fastmcp.py:312 `params.get('arguments') or {}` "
        "turns a falsy non-object (\"\", 0, false, []) into {} and runs the tool with its "
        "defaults, while server.py:508-512 refuses the same call with "
        "arguments_must_be_object; a malformed worker request mutates state instead of "
        "being refused; production caller FallbackFastMCP.run -> _dispatch tools/call"
    ),
)
def test_worker_refuses_falsy_non_object_arguments() -> None:
    _, refusal, calls = _dispatch_bump("")
    assert refusal is not None and refusal.code == -32602, "empty-string arguments were accepted"
    assert calls == []


def test_worker_refuses_truthy_non_object_arguments() -> None:
    _, refusal, calls = _dispatch_bump("x")
    assert refusal is not None and refusal.code == -32602
    assert calls == []


# --- 6. both transports: an exception with an empty message gives an empty error -------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/stdio_fastmcp.py:325-326 and server.py:525-527 report "
        "str(exc)[:2000] only: a tool raising TimeoutError() (empty message; "
        "concurrent.futures waits in launch/validation code) answers isError with an "
        "empty text, so the manager sees a failure without any cause; production caller "
        "both stdio loops' tools/call"
    ),
)
def test_empty_message_exception_names_its_cause(stdlib_server) -> None:
    def waits() -> dict[str, Any]:
        """Raise a timeout with no message."""
        raise TimeoutError()

    tools = {"waits": waits}
    params = {"name": "waits", "arguments": {}}
    worker = stdio_fastmcp._dispatch("srv", tools, "tools/call", params, 1)
    server = stdlib_server._stdio_tools_call(tools, params)
    for reply in (worker, server):
        assert reply["isError"] is True
        assert reply["content"][0]["text"].strip() != "", "isError reply carries no cause"


def test_message_exception_keeps_its_cause(stdlib_server) -> None:
    def waits() -> dict[str, Any]:
        """Raise an error with a message."""
        raise ValueError("boom")

    tools = {"waits": waits}
    params = {"name": "waits", "arguments": {}}
    worker = stdio_fastmcp._dispatch("srv", tools, "tools/call", params, 1)
    server = stdlib_server._stdio_tools_call(tools, params)
    for reply in (worker, server):
        assert reply["isError"] is True
        assert reply["content"][0]["text"] == "boom"


# --- uncovered branches that already behave (riskiest framing paths) -------------------


def test_worker_oversized_line_is_refused_and_framing_survives(monkeypatch) -> None:
    monkeypatch.setattr(stdio_fastmcp, "MAX_LINE_BYTES", 64)
    big = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"pad":"' + b"x" * 200 + b'"}}\n'
    replies = _worker_loop(monkeypatch, big + _request(2, "ping"), {"echo": _echo})
    assert [r.get("error", {}).get("message") for r in replies if "error" in r] == [
        "request_too_large"
    ]
    assert _by_id(replies)[2]["result"] == {}


def test_stdlib_server_oversized_line_is_refused_and_framing_survives(
    stdlib_server, monkeypatch
) -> None:
    monkeypatch.setattr(stdlib_server, "_FALLBACK_MAX_LINE_BYTES", 64)
    big = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"pad":"' + b"x" * 200 + b'"}}\n'
    replies = _server_loop(
        stdlib_server, monkeypatch, big + _request(2, "ping"), {"echo": _echo}
    )
    assert [r.get("error", {}).get("message") for r in replies if "error" in r] == [
        "request_too_large"
    ]
    assert _by_id(replies)[2]["result"] == {}


def test_stdlib_server_refuses_an_id_less_tools_call_without_running_it(
    stdlib_server, monkeypatch
) -> None:
    calls: list[str] = []

    def launch(text: str) -> dict[str, Any]:
        """Record that the tool ran."""
        calls.append(text)
        return {"ok": True}

    message = {"jsonrpc": "2.0", "method": "tools/call", "params": {
        "name": "launch", "arguments": {"text": "x"}}}
    raw = json.dumps(message).encode("utf-8") + b"\n" + _request(2, "ping")
    replies = _server_loop(stdlib_server, monkeypatch, raw, {"launch": launch})
    assert calls == []
    assert {"code": -32600, "message": "id_required"} in [r.get("error") for r in replies]
