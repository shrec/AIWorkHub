"""The agentic-CLI backend behind the manager loop's ``ManagerBackend`` protocol.

RM-2026-00067 phase 1, card 2. :mod:`aiworkhub.manager_loop` owns the
provider-neutral half -- the session record, the rehydration brief, the
orchestrator -- and launches nothing. This module is the other half: one
manager conversation carried by one agentic CLI (``claude_cli``, ``codex_cli``
or ``opencode_cli``) on the HOST. There is no AppContainer, no Landlock jail
and no worker MCP runtime here; those belong to the worker lane, which claims a
card and confines it. The manager is the operator's own seat.

Reused, found through Source Graph rather than respelled:

* :func:`aiworkhub.runtime_adapters.build_runtime_command` -- the per-adapter
  argv/cwd plan the worker lane already builds: ``--output-format stream-json``
  for Claude, ``exec --json`` for Codex, ``run --format json`` for OpenCode,
  non-interactive, with model selection and executable resolution.
* :func:`aiworkhub.runtime_adapters.classify_provider_outcome` -- the named
  verdict for a non-zero provider exit, carried into the ``error`` event.
* :func:`aiworkhub.context_capture._message_text` -- the existing projection of
  a Claude message's completed text blocks into one string.
* :func:`aiworkhub.workforce_catalog.catalog_declares_route` -- the existing
  workforce registry, which decides whether ``(backend_id, model)`` is a route
  this repository actually declares.
* :func:`aiworkhub.platform_io.terminate_process_tree` and
  :func:`aiworkhub.platform_io.is_windows` -- the process kill facade and the
  one platform predicate. Nothing here calls ``os.kill``; nothing runs through
  a shell; every launch is an argv list.

Deliberately NOT reused, with the reason:

* :func:`aiworkhub.provider_usage.read_provider_usage` summarizes a *completed*
  stdout log by path. A turn must emit events while the process still runs, so
  the terminal event's own provider-reported ``usage`` mapping is carried
  through unchanged instead of being re-derived after exit.
* :func:`aiworkhub.manager_transcript_capture.extract_codex_completed_message`
  parses the Codex App Server mux JSON-RPC protocol (``item/completed``), not
  the ``codex exec --json`` stream this backend reads.
* ``process_launcher.ProcessManager`` is worker-only: it claims a card and
  provisions a sandbox and a worker MCP runtime around every launch. A manager
  turn is none of those, so this module spawns its own child directly.

A line the translator does not recognize is skipped, never fatal. Each turn is
planned by :func:`runtime_adapters.build_manager_command`, the host-side plan:
a worker is confined, the owner's manager seat is not.
"""

from __future__ import annotations

import dataclasses
import difflib
import json
import os
import queue
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Iterator, Mapping, Sequence

from . import cli_model_discovery, context_capture, platform_io, runtime_adapters, workforce_catalog
from .manager_chat_budget import valid_cost as _cost_value
from .manager_loop import TURN_TERMINAL_TYPES, ManagerLoopError, keep_tail

MANAGER_BACKEND_IDS: tuple[str, ...] = ("claude_cli", "codex_cli", "opencode_cli")
# The manager turn default silence window: a turn is cut off only when no stdout
# line arrives for this long; a turn that keeps streaming is never cut off.
DEFAULT_TURN_TIMEOUT_SECONDS = 3600.0
# After the provider's terminal event (its result / turn.completed / error) the
# CLI gets this long to exit; one still running then has its process tree ended
# and the turn's held terminal event is emitted (a non-zero exit inside it still
# replaces a clean end, NF-2026-01232). The silence window stops applying there.
TERMINAL_EXIT_GRACE_SECONDS = 5.0
MAX_ERROR_DETAIL_CHARS = 500
MAX_STDERR_CHARS = 2000
REAP_TIMEOUT_SECONDS = 5.0
# The owner is waiting on Stop, so close() gets a short graceful window.
CLOSE_GRACE_SECONDS = 1.0
# The stdout lines read ahead of the turn; a full queue back-pressures the reader.
MAX_PENDING_LINES = 1024
_PUMP_FULL_RECHECK_SECONDS = 0.1
# NF-2026-03367: a turn checks its CLI this often. Once the CLI exited with no end event,
# what is already queued gets this exit grace, then the turn ends as an exit.
_PROVIDER_POLL_SECONDS = 0.2
_PROVIDER_EXIT_GRACE_SECONDS = 1.0
# The ``error`` detail of a turn ended by close() (the loop records it as turn_stopped).
TURN_STOPPED_DETAIL = "manager_turn_stopped"
# NF-2026-03172: a claude manager turn takes stream-json input on stdin, and the CLI echoes
# each line back once it takes it up; at most this many injected lines wait for that echo.
CLAUDE_STREAM_INPUT_TOKENS: tuple[str, ...] = (
    "--input-format", "stream-json", "--replay-user-messages",
)
MAX_INJECTED_PENDING = 16

# The conversation id spellings the three CLIs report; the first non-empty one
# seen in a turn is what the next turn resumes.
_CONVERSATION_KEYS = ("session_id", "sessionID", "thread_id", "threadId", "conversation_id")
# Claude's worker argv forbids session persistence, which is exactly what a
# multi-turn manager conversation needs, so this one token is dropped.
_CLAUDE_NO_PERSIST = "--no-session-persistence"
# Codex's ``--ephemeral`` likewise keeps no session, so ``exec resume`` would
# find nothing to resume (measured, Codex CLI 0.156.1).
_DROPPED_TOKENS: Mapping[str, frozenset[str]] = MappingProxyType(
    {"claude_cli": frozenset({_CLAUDE_NO_PERSIST}), "codex_cli": frozenset({"--ephemeral"})}
)
# Where each CLI's grammar allows its resume tokens: after the executable for
# Claude, after the ``exec``/``run`` subcommand for Codex and OpenCode.
_RESUME_GRAMMAR: Mapping[str, tuple[int, str]] = MappingProxyType(
    {"claude_cli": (1, "--resume"), "codex_cli": (2, "resume"), "opencode_cli": (2, "--session")}
)
# Only Claude has a verified argv spelling for an MCP config in this repository;
# OpenCode takes its config through OPENCODE_CONFIG_CONTENT instead, so a config
# asked for on another backend is refused rather than silently dropped.
_MCP_CONFIG_FLAGS: Mapping[str, str] = MappingProxyType({"claude_cli": "--mcp-config"})
_CODEX_TOOL_ITEMS = frozenset({"command_execution", "mcp_tool_call", "file_change", "web_search"})


def _turn_error(source: str, detail: str) -> dict[str, Any]:
    """One loop ``error`` event, bounded so a hostile provider cannot flood the log."""
    payload = {"source": source, "error": str(detail)[:MAX_ERROR_DETAIL_CHARS]}
    return {"type": "error", "payload": payload}


OUTPUT_TAIL_BYTES = 8 * 1024
_CLAUDE_COMMAND_TOOLS = frozenset({"Bash"})
_CLAUDE_EDIT_TOOLS = frozenset({"Edit", "MultiEdit", "Write"})


@dataclasses.dataclass
class TurnContext:
    """What one turn's translator remembers between lines.

    ``calls`` pairs an open tool call with its result across lines. Claude's
    ``context_fill`` reads the LAST assistant call's usage and model, not the
    turn total, so both are kept here too, refreshed from every ``assistant`` line.
    """

    calls: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    last_usage: dict[str, Any] = dataclasses.field(default_factory=dict)
    model: str = ""
    steps: dict[str, Any] = dataclasses.field(default_factory=dict)
    reasoning_redacted: int = 0
    # NF-2026-03154: claude's cumulative cost before this turn, and the newest total it
    # reported (``None`` until one did); the backend carries the latter to the next turn.
    cost_before: float = 0.0
    cost_total: float | None = None


def _count(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) and value > 0 else 0


def _usage(
    input_: Any, cache_read: Any, cache_write: Any, output: Any, window: Any,
    raw: Mapping[str, Any], *, fill: int | None = None, cost: Any = None,
) -> dict[str, Any]:
    """Provider usage in the one shape the console and rotation read (spec §4).

    ``fill`` is the already-summed numerator for ``context_fill``; ``None``
    means it cannot be computed (no window, or no per-call usage to read it
    from), never that it is zero. ``cost`` is this turn's cost in USD; ``None``
    means the provider reported none, never that it was free.
    """
    counts = {
        "input": _count(input_), "cache_read": _count(cache_read),
        "cache_write": _count(cache_write), "output": _count(output),
    }
    size = _count(window)
    fill_ratio = round(fill / size, 4) if size and fill is not None else None
    return {
        **counts, "context_window": size or None, "context_fill": fill_ratio,
        "cost_usd": _cost_value(cost), "raw": dict(raw),
    }


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(block.get("text") or "") for block in content
            if isinstance(block, Mapping) and block.get("type") == "text"
        )
    return "" if content is None else json.dumps(content, default=str)


def _command(
    call_id: str, command: str, *, status: str, exit_code: Any = None, output: str = "", cwd: str = "",
) -> dict[str, Any]:
    return {"type": "command", "payload": {
        "call_id": call_id, "command": command, "cwd": cwd, "status": status,
        "exit_code": exit_code if isinstance(exit_code, int) else None,
        "output_tail": keep_tail(output, OUTPUT_TAIL_BYTES), "output_bytes": len(output.encode("utf-8")),
    }}


def _file_change(call_id: str, path: str, pairs: list[tuple[str, str]], kind: str) -> dict[str, Any]:
    """One file change; each (before, after) pair becomes one hunk of a unified diff."""
    lines: list[str] = []
    added = removed = 0
    for before, after in pairs:
        hunk = list(difflib.unified_diff(
            before.splitlines(), after.splitlines(), f"a/{path}", f"b/{path}", lineterm="",
        ))
        body = hunk[2:]  # past the ---/+++ header; a content line "+++x" still counts as one added line
        added += sum(1 for line in body if line.startswith("+"))
        removed += sum(1 for line in body if line.startswith("-"))
        lines.extend(body if lines else hunk)
    return {"type": "file_change", "payload": {
        "call_id": call_id, "path": path, "kind": kind, "diff": "\n".join(lines),
        "added": added, "removed": removed,
    }}


def _tool_call(call_id: str, name: str, request: Any) -> dict[str, Any]:
    return {"type": "tool_call", "payload": {"call_id": call_id, "name": name, "input": request}}


def _tool_result(call_id: str, name: str, output: Any, failed: bool) -> dict[str, Any]:
    return {"type": "tool_result", "payload": {
        "call_id": call_id, "name": name, "output": output, "is_error": failed,
    }}


def _call_tokens(usage: Mapping[str, Any]) -> int | None:
    """The context one Claude model call held (input + cache read + cache write); ``None`` without usage."""
    if not usage:
        return None
    return (
        _count(usage.get("input_tokens"))
        + _count(usage.get("cache_read_input_tokens"))
        + _count(usage.get("cache_creation_input_tokens"))
    )


def _turn_end(usage: Mapping[str, Any] | None, context: TurnContext | None = None) -> dict[str, Any]:
    """The turn's final event; ``usage`` appears only when the provider reported it and
    ``reasoning_redacted`` only when the turn had thinking blocks with no text."""
    payload: dict[str, Any] = {"usage": dict(usage)} if usage else {}
    if context is not None and context.reasoning_redacted:
        payload["reasoning_redacted"] = context.reasoning_redacted
    return {"type": "turn_end", "payload": payload}


def _assistant_text(value: Any) -> list[dict[str, Any]]:
    text = str(value or "").strip()
    return [{"type": "assistant_text", "payload": {"text": text}}] if text else []


def _reasoning(value: Any, context: TurnContext | None = None) -> list[dict[str, Any]]:
    """One bounded model-reasoning event; thinking is evidence, not a secret.

    A block the model sent without text is counted on ``context`` (NF-2026-01977),
    never dropped silently: the turn's ``turn_end`` reports it.
    """
    text = str(value or "").strip()
    if not text and context is not None:
        context.reasoning_redacted += 1
    return [{"type": "reasoning", "payload": {"text": text}}] if text else []


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _claude_usage(event: Mapping[str, Any], context: TurnContext) -> dict[str, Any] | None:
    """Turn totals from ``result.usage``; ``context_fill`` from the last call instead (W1-P1b)."""
    usage = _mapping(event.get("usage"))
    if not usage:
        return None
    model_usage = _mapping(event.get("modelUsage"))
    if context.model and context.model in model_usage:
        window = _mapping(model_usage[context.model]).get("contextWindow")
    else:
        windows = [_count(_mapping(entry).get("contextWindow")) for entry in model_usage.values()]
        window = max(windows, default=0)
    fill = _call_tokens(context.last_usage)
    # NF-2026-03154: ``total_cost_usd`` is cumulative over the conversation, also across
    # ``--resume``; this turn's cost is the difference to what the turns before reported.
    # A missing, invalid or zero total is "not reported": no cost, ``cost_total`` untouched.
    total = _cost_value(event.get("total_cost_usd"))
    cost: float | None = None
    if total:
        context.cost_total = float(total)
        cost = total - context.cost_before if total >= context.cost_before else total
    return _usage(
        usage.get("input_tokens"), usage.get("cache_read_input_tokens"),
        usage.get("cache_creation_input_tokens"), usage.get("output_tokens"), window, usage,
        fill=fill, cost=cost,
    )


def _claude_tool_use(block: Mapping[str, Any], context: TurnContext) -> list[dict[str, Any]]:
    call_id, name = str(block.get("id") or ""), str(block.get("name") or "")
    context.calls[call_id] = {"name": name, "input": block.get("input")}
    if name in _CLAUDE_COMMAND_TOOLS:
        return [_command(call_id, str(_mapping(block.get("input")).get("command") or ""), status="running")]
    if name in _CLAUDE_EDIT_TOOLS:
        return []  # shown once its result proves the write happened
    return [_tool_call(call_id, name, block.get("input"))]


def _claude_file_changes(
    call_id: str, name: str, request: Mapping[str, Any], output: str,
) -> list[dict[str, Any]]:
    path = str(request.get("file_path") or "")
    if name == "Write":
        kind = "add" if output.startswith("File created") else "update"
        return [_file_change(call_id, path, [("", str(request.get("content") or ""))], kind)]
    edits = request.get("edits") if name == "MultiEdit" else [request]
    pairs = [
        (str(e.get("old_string") or ""), str(e.get("new_string") or ""))
        for e in edits or [] if isinstance(e, Mapping)
    ]
    return [_file_change(call_id, path, pairs, "update")]


def _claude_tool_result(block: Mapping[str, Any], context: TurnContext) -> list[dict[str, Any]]:
    call_id = str(block.get("tool_use_id") or "")
    call = context.calls.pop(call_id, {"name": "", "input": None})
    name, request, failed = call["name"], _mapping(call["input"]), bool(block.get("is_error"))
    output = _result_text(block.get("content"))
    if name in _CLAUDE_COMMAND_TOOLS:
        status = "failed" if failed else "completed"
        return [_command(call_id, str(request.get("command") or ""), status=status, output=output)]
    if name in _CLAUDE_EDIT_TOOLS and not failed:
        return _claude_file_changes(call_id, name, request, output)
    shown = [_tool_call(call_id, name, call["input"])] if name in _CLAUDE_EDIT_TOOLS else []
    return [*shown, _tool_result(call_id, name, block.get("content"), failed)]


def _delta(kind: str, text: Any) -> list[dict[str, Any]]:
    """A streamed fragment for display only; the orchestrator never records it."""
    text = str(text or "")
    return [{"type": "delta", "payload": {"kind": kind, "text": text}}] if text else []


def _claude_delta(event: Mapping[str, Any]) -> list[dict[str, Any]]:
    inner = _mapping(event.get("event"))
    if inner.get("type") != "content_block_delta":
        return []
    delta = _mapping(inner.get("delta"))
    if delta.get("type") == "text_delta":
        return _delta("text", delta.get("text"))
    if delta.get("type") == "thinking_delta":
        return _delta("reasoning", delta.get("thinking"))
    return []


def _claude_events(event: Mapping[str, Any], context: TurnContext) -> list[dict[str, Any]]:
    """Claude ``stream-json``: assistant/user content blocks, then the result event."""
    kind = str(event.get("type") or "")
    if kind == "stream_event":
        return _claude_delta(event)
    if kind == "result":
        return [_turn_end(_claude_usage(event, context), context)]
    if kind == "system" and event.get("subtype") == "compact_boundary":
        return [_claude_compacted(event)]
    message = _mapping(event.get("message"))
    if kind == "assistant":
        context.model = str(message.get("model") or context.model)
        usage = _mapping(message.get("usage"))
        if usage:
            context.last_usage = dict(usage)
    content = message.get("content")
    # NF-2026-02329: user-role text (a compaction summary, an interrupt notice, a hook
    # injection) is never the manager's reply; a user line yields only its tool results.
    events = _assistant_text(context_capture._message_text(content)) if kind == "assistant" else []
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, Mapping):
            continue
        if block.get("type") == "tool_use":
            events.extend(_claude_tool_use(block, context))
        elif block.get("type") == "tool_result":
            events.extend(_claude_tool_result(block, context))
        elif block.get("type") == "thinking":
            events.extend(_reasoning(block.get("thinking"), context))
        elif block.get("type") == "redacted_thinking":
            events.extend(_reasoning("", context))
    return events


def _claude_compacted(event: Mapping[str, Any]) -> dict[str, Any]:
    """Claude ``system``/``compact_boundary``: the provider compacted its own context."""
    metadata = _mapping(event.get("compact_metadata"))
    pre_tokens = metadata.get("pre_tokens")
    if isinstance(pre_tokens, bool) or not isinstance(pre_tokens, int):
        pre_tokens = None
    trigger = metadata.get("trigger")
    return {
        "type": "provider_compacted",
        "payload": {"trigger": trigger if isinstance(trigger, str) else "", "pre_tokens": pre_tokens},
    }


def _codex_usage(usage: Any) -> dict[str, Any] | None:
    usage = _mapping(usage)
    if not usage:
        return None
    cached = _count(usage.get("cached_input_tokens"))
    # Codex counts cached tokens inside input_tokens; the fixture confirms it when cached <= input.
    return _usage(
        max(_count(usage.get("input_tokens")) - cached, 0), cached,
        usage.get("cache_write_input_tokens"), usage.get("output_tokens"), 0, usage,
    )


def _codex_events(event: Mapping[str, Any], context: TurnContext) -> list[dict[str, Any]]:
    """Codex ``exec --json``: item events, then the completed turn's usage."""
    kind = str(event.get("type") or "")
    if kind == "turn.completed":
        return [_turn_end(_codex_usage(event.get("usage")), context)]
    if kind == "turn.failed":
        # NF-2026-01232: the provider's own reason, e.g. its HTTP 400 message.
        return [_turn_error("provider", str(_mapping(event.get("error")).get("message") or "turn_failed"))]
    item = _mapping(event.get("item"))
    item_type = str(item.get("type") or "")
    if not kind.startswith("item.") or not item_type:
        return []
    if item_type in ("agent_message", "agentMessage"):
        return _assistant_text(item.get("text"))
    call_id, done = str(item.get("id") or ""), kind == "item.completed"
    if item_type == "command_execution":
        code = item.get("exit_code") if done else None
        status = "running" if not done else ("completed" if code == 0 else "failed")
        return [_command(
            call_id, str(item.get("command") or ""), status=status, exit_code=code,
            output=str(item.get("aggregated_output") or ""),
        )]
    if item_type == "file_change":
        changes = item.get("changes") if done else None
        return [
            {"type": "file_change", "payload": {
                "call_id": call_id, "path": str(change.get("path") or ""),
                "kind": str(change.get("kind") or "update"), "diff": "", "added": 0, "removed": 0,
            }}
            for change in changes or [] if isinstance(change, Mapping)
        ]
    if item_type not in _CODEX_TOOL_ITEMS:
        return []
    if done:
        output = item.get("aggregated_output") or item.get("output") or item.get("result")
        return [_tool_result(call_id, item_type, output, str(item.get("status") or "") == "failed")]
    return [_tool_call(call_id, item_type, item.get("arguments"))]


def _opencode_call_id(part: Mapping[str, Any]) -> str:
    return str(part.get("id") or part.get("callID") or part.get("partID") or "")


def _opencode_command(
    call_id: str, request: Mapping[str, Any], state: Mapping[str, Any], status: str,
) -> dict[str, Any]:
    metadata = _mapping(state.get("metadata"))
    nested = _mapping(metadata.get("metadata"))
    code = nested.get("exit") if "exit" in nested else metadata.get("exit")
    code = code if isinstance(code, int) else None
    if status == "error":
        shown = "failed"
    elif status != "completed":
        shown = "running"
    elif code is not None and code != 0:
        shown = "failed"
    else:
        shown = "completed"
    return _command(
        call_id, str(request.get("command") or ""), status=shown, exit_code=code,
        output=str(state.get("output") or ""),
    )


def _opencode_tool(part: Mapping[str, Any], context: TurnContext) -> list[dict[str, Any]]:
    state = _mapping(part.get("state"))
    name = str(part.get("tool") or part.get("name") or state.get("title") or "tool")
    call_id = _opencode_call_id(part)
    status = str(state.get("status") or "")
    done, failed = status in ("completed", "error"), status == "error"
    request = _mapping(state.get("input") or part.get("input"))
    if name in ("shell", "bash"):
        return [_opencode_command(call_id, request, state, status)]
    if name in ("write", "edit") and status == "completed":
        path = str(request.get("path") or request.get("filePath") or "")
        if name == "write":
            output = str(state.get("output") or "")
            kind = "add" if output.startswith("Created") else "update"
            return [_file_change(call_id, path, [("", str(request.get("content") or ""))], kind)]
        pairs = [(str(request.get("oldString") or ""), str(request.get("newString") or ""))]
        return [_file_change(call_id, path, pairs, "update")]
    if not done:
        context.calls[call_id] = {"name": name}
        return [_tool_call(call_id, name, request or part.get("input"))]
    seen_running = context.calls.pop(call_id, None) is not None
    result = _tool_result(call_id, name, state.get("output"), failed)
    return [result] if seen_running else [_tool_call(call_id, name, request or part.get("input")), result]


def _opencode_events(event: Mapping[str, Any], context: TurnContext) -> list[dict[str, Any]]:
    """OpenCode ``run --format json`` and part updates: text, thinking, tools, then step finish."""
    kind = str(event.get("type") or "").strip().lower()
    part = _mapping(event.get("part"))
    part_type = str(part.get("type") or "").strip().lower().replace("-", "_")
    if kind.endswith("part.updated") or kind.endswith("part_updated"):
        kind = part_type
    elif part_type and kind not in ("text", "reasoning", "tool", "step_finish", "step_start"):
        kind = part_type
    if kind in ("step_finish", "stepfinish"):
        tokens = _mapping(part.get("tokens") or event.get("tokens"))
        if tokens:
            steps = context.steps
            if not steps:
                steps.update(count=0, input=0, cache_read=0, cache_write=0, output=0)
            cache = _mapping(tokens.get("cache"))
            steps["count"] += 1
            steps["input"] += _count(tokens.get("input"))
            steps["cache_read"] += _count(cache.get("read"))
            steps["cache_write"] += _count(cache.get("write"))
            steps["output"] += _count(tokens.get("output"))
            steps["last"] = dict(tokens)
            # NF-2026-03154: the turn's cost is the sum of its steps' own numeric ``cost``.
            cost = _cost_value(part.get("cost", event.get("cost")))
            if cost is not None:
                steps["cost"] = steps.get("cost", 0.0) + cost
        return []
    if kind == "text":
        return _assistant_text(part.get("text") or event.get("text"))
    if kind in ("reasoning", "thinking"):
        return _reasoning(part.get("text") or part.get("thinking") or event.get("text"), context)
    return _opencode_tool(part, context) if kind == "tool" else []


REASONING_LEVELS = frozenset({"low", "medium", "high", "xhigh", "max"})


# NF-2026-01977: a ``--thinking-display`` rejection belongs to the one CLI binary
# that refused it -- its resolved path plus size and mtime -- so a different
# claude binary keeps the flag and a replaced one is probed again. Per process,
# reset on server restart, and bounded: past the cap the oldest identity goes.
CliIdentity = tuple[str, int, int]
_THINKING_DISPLAY_REJECTIONS_MAX = 32
_THINKING_DISPLAY_REJECTIONS: dict[CliIdentity, bool] = {}
_THINKING_DISPLAY_LOCK = threading.Lock()


def cli_identity(executable: str) -> CliIdentity:
    """``(resolved path, size, mtime_ns)`` of one CLI; an unreadable binary stats as ``-1``."""
    resolved = shutil.which(executable) or executable
    try:
        path = str(Path(resolved).resolve())
        stat = os.stat(path)
    except OSError:
        return (str(resolved), -1, -1)
    return (path, int(stat.st_size), int(stat.st_mtime_ns))


def thinking_display_rejected(identity: CliIdentity | None) -> bool:
    """Whether this exact binary refused ``--thinking-display``; an unknown one has not."""
    if identity is None:
        return False
    with _THINKING_DISPLAY_LOCK:
        return identity in _THINKING_DISPLAY_REJECTIONS


def record_thinking_display_rejection(identity: CliIdentity) -> None:
    with _THINKING_DISPLAY_LOCK:
        _THINKING_DISPLAY_REJECTIONS.pop(identity, None)
        _THINKING_DISPLAY_REJECTIONS[identity] = True
        while len(_THINKING_DISPLAY_REJECTIONS) > _THINKING_DISPLAY_REJECTIONS_MAX:
            del _THINKING_DISPLAY_REJECTIONS[next(iter(_THINKING_DISPLAY_REJECTIONS))]


def thinking_display_state(identity: CliIdentity) -> dict[str, Any]:
    """The flag's state for one claude binary, carried on its turns' ``turn_end``."""
    path, size, mtime_ns = identity
    return {
        "flag": "--thinking-display",
        "state": "rejected" if thinking_display_rejected(identity) else "enabled",
        "executable": path, "size": size, "mtime_ns": mtime_ns,
    }


def manager_stream_tokens(backend_id: str, level: str = "", identity: CliIdentity | None = None) -> list[str]:
    """Flags that make a manager turn show thinking and honor a chosen depth.

    OpenCode hides thinking blocks unless ``--thinking`` is set. Claude's
    stream stays dark until partial messages are requested, and in ``-p
    stream-json`` mode it leaves the thinking display to the API default, which
    for claude-opus-5 is omitted: thinking blocks arrive with empty text
    (measured on CLI 2.1.280: 6 blocks, 0 chars; with ``--thinking-display
    summarized``: 5 blocks, 5995 chars). Effort tokens are added only for a
    level the CLI documents.

    When the claude binary ``identity`` (see :func:`cli_identity`) once rejected
    ``--thinking-display`` (see ``CliManagerBackend._turn``), the flag is dropped
    for that binary only, while ``--include-partial-messages`` and any
    ``--effort`` handling stay unchanged.
    """

    cleaned = str(level or "").strip().lower()
    if cleaned not in REASONING_LEVELS:
        cleaned = ""
    if backend_id == "opencode_cli":
        return ["--thinking"]
    if backend_id == "claude_cli":
        tokens = ["--include-partial-messages"]
        if not thinking_display_rejected(identity):
            tokens += ["--thinking-display", "summarized"]
        if cleaned:
            tokens.extend(("--effort", cleaned))
        return tokens
    if backend_id == "codex_cli" and cleaned:
        return ["-c", f'model_reasoning_effort="{cleaned}"']
    return []


def apply_manager_stream_tokens(
    backend_id: str, argv: list[str], level: str = "", identity: CliIdentity | None = None,
) -> list[str]:
    tokens = manager_stream_tokens(backend_id, level, identity)
    if not tokens:
        return list(argv)
    if backend_id == "codex_cli" and argv and argv[-1] == "-":
        return [*argv[:-1], *tokens, "-"]
    return [*argv, *tokens]


_TRANSLATORS: Mapping[str, Callable[[Mapping[str, Any], TurnContext], list[dict[str, Any]]]] = MappingProxyType(
    {
        "claude_cli": _claude_events,
        "codex_cli": _codex_events,
        "opencode_cli": _opencode_events,
    }
)


def flush(backend_id: str, context: TurnContext) -> list[dict[str, Any]]:
    """The turn's closing events a backend's own stream does not supply by itself.

    Only OpenCode needs this: its ``step_finish`` lines no longer carry their own
    ``turn_end`` (W1-P1b), so their usage is summed here into exactly one. Claude
    and Codex end their own turn with their own final event, so they get ``[]``.
    """
    if backend_id != "opencode_cli":
        return []
    steps = context.steps
    if not steps:
        return [_turn_end(None, context)]
    usage = _usage(
        steps["input"], steps["cache_read"], steps["cache_write"], steps["output"], 0,
        {"steps": steps["count"], "last": steps.get("last") or {}},
        cost=steps.get("cost"),
    )
    return [_turn_end(usage, context)]


_PROVISIONAL_USAGE_COUNTS = (
    "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
)


def _provisional_claude_result(backend_id: str, event: Mapping[str, Any]) -> bool:
    """NF-2026-02424: a claude ``result`` that does not end the turn.

    The CLI reports an all-zero usage with ``iterations: []`` (e.g. for an
    injected task-notification) and then continues the same turn with more
    assistant text and a real ``result``. Only that exact shape is provisional:
    ``usage: {}`` (no ``iterations`` key) or any non-zero count is a real end.
    """
    if backend_id != "claude_cli" or str(event.get("type") or "") != "result":
        return False
    usage = event.get("usage")
    if not isinstance(usage, Mapping) or "iterations" not in usage or usage["iterations"] != []:
        return False
    return all(
        type(usage.get(key)) is int and usage.get(key) == 0 for key in _PROVISIONAL_USAGE_COUNTS
    )


def _failed_result_subtype(event: Mapping[str, Any]) -> bool:
    """A Claude ``result`` whose subtype is not ``success`` (``error_during_execution``,
    ``error_max_turns``, ...) is a failure even when it carries ``is_error: false``."""
    if str(event.get("type") or "") != "result":
        return False
    subtype = event.get("subtype")
    return isinstance(subtype, str) and subtype.strip().lower() not in ("", "success")


def _provider_error(event: Mapping[str, Any]) -> dict[str, Any] | None:
    """The provider's own failure report, or ``None`` when the event is not one."""
    failed = str(event.get("type") or "") == "error" or event.get("is_error")
    if not failed and not _failed_result_subtype(event):
        return None
    reported = event.get("error")
    if isinstance(reported, Mapping):
        # NF-2026-01232: the provider's message, not only its error class name.
        said = reported.get("message") or _mapping(reported.get("data")).get("message")
        detail = ": ".join(str(part) for part in (reported.get("name"), said) if part) or "provider_error"
    else:
        # A Claude ``result`` failure carries its text in ``result`` and the
        # subtype ``success``; that word is never a failure detail.
        texts = (event.get(key) for key in ("error", "result", "message"))
        detail = next((t for t in texts if isinstance(t, str) and t.strip()), None)
        subtype = event.get("subtype")
        if detail is None and isinstance(subtype, str) and subtype.strip():
            detail = subtype
        if detail is None or detail.strip().lower() == "success":
            detail = "provider_error"
    return _turn_error("provider", str(detail))


def translate(backend_id: str, event: Any, context: TurnContext | None = None) -> list[dict[str, Any]]:
    """One provider event as loop events; an unrecognized one yields nothing at all.

    ``context`` pairs a tool call with its result across lines; one turn shares one.
    """
    if not isinstance(event, Mapping):
        return []
    failure = _provider_error(event)
    if failure is not None:
        return [failure]
    translator = _TRANSLATORS.get(backend_id)
    return translator(event, context if context is not None else TurnContext()) if translator is not None else []


def conversation_id_of(event: Mapping[str, Any]) -> str:
    """The provider conversation id this event reports, or ``""`` when it reports none."""
    for key in _CONVERSATION_KEYS:
        value = event.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _maybe_record_claude_resolution(
    backend_id: str, model: str, repo: Path, event: Mapping[str, Any]
) -> None:
    """Best effort: a resolved alias is worth recording, never worth failing a turn for."""

    if backend_id != "claude_cli" or model not in cli_model_discovery.CLAUDE_CLI_ALIASES:
        return
    if event.get("type") != "system" or event.get("subtype") != "init":
        return
    resolved = str(event.get("model") or "").strip()
    if not resolved:
        return
    try:
        cli_model_discovery.record_claude_resolution(repo, model, resolved)
    except Exception:  # noqa: BLE001 -- recording is observability, never a turn failure
        pass


def resume_argv(backend_id: str, argv: Sequence[str], conversation_id: str) -> list[str]:
    """Insert this CLI's resume tokens where its own grammar requires them."""
    tokens = list(argv)
    if not conversation_id or backend_id not in _RESUME_GRAMMAR:
        return tokens
    index, flag = _RESUME_GRAMMAR[backend_id]
    if backend_id == "codex_cli":
        tokens = _codex_resume_options(tokens)
    return tokens[:index] + [flag, conversation_id] + tokens[index:]


def _codex_resume_options(tokens: list[str]) -> list[str]:
    """``codex exec resume`` refuses ``-s`` and ``-C`` (measured, 0.156.1):
    the sandbox moves to its ``-c sandbox_mode=`` spelling, and ``-C`` is
    dropped because the turn already runs with the plan's cwd."""

    out: list[str] = []
    rest = iter(tokens)
    for token in rest:
        if token == "-s":
            out.extend(("-c", f'sandbox_mode="{next(rest, "")}"'))
        elif token == "-C":
            next(rest, None)
        else:
            out.append(token)
    return out


def _spawn_cli(
    argv: Sequence[str],
    cwd: str | None,
    stdin_text: str | None = None,
    env: Mapping[str, str] | None = None,
) -> Any:
    """Start one non-interactive CLI turn in its own process group; argv list, no shell.

    ``env`` seat bindings MERGE over the inherited environment; ``None``
    inherits unchanged. A wholesale replace kills the child in milliseconds
    (measured: Bun/opencode dies on missing SystemRoot with no provider
    signal) -- the seat is the owner's own, so inheritance matches the
    claude seat; scoping lives in the MCP allowlists, not env scrubbing.
    With ``cwd`` given, ``PWD`` is bound to ``str(cwd)`` after the merge, so
    a child that resolves its directory from ``PWD`` works in ``cwd``.
    """
    grouping: dict[str, Any] = (
        {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
        if platform_io.is_windows()
        else {"start_new_session": True}
    )
    # The argv list comes from build_runtime_command; shell=False is the default
    # and is never overridden, so no provider text is ever interpreted as a command.
    child_env = dict(os.environ, **dict(env)) if env is not None else None
    if cwd is not None:
        # Popen(cwd=) leaves the inherited PWD stale; OpenCode takes its directory from PWD.
        child_env = {**(child_env if child_env is not None else os.environ), "PWD": str(cwd)}
    process = subprocess.Popen(
        list(argv),
        cwd=cwd,
        env=child_env,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        **grouping,
    )
    if platform_io.is_windows():
        _bind_turn_job(process)
    # NF-2026-03172: a stream-json turn keeps its stdin open and writes nothing here; the
    # backend's one feeder thread owns it (first line, injected lines, the close).
    if stdin_text is not None and "--input-format" not in argv:

        def _feed() -> None:
            try:
                process.stdin.write(stdin_text)
            except (OSError, ValueError):
                pass
            finally:
                try:
                    process.stdin.close()
                except OSError:
                    pass

        threading.Thread(target=_feed, daemon=True).start()
    return process


_TURN_JOB_ATTR = "_aiworkhub_turn_job"  # the Windows Job handle a turn's CLI carries


def _bind_turn_job(process: Any) -> None:
    """Windows: put the turn's CLI in its own Job that permits breakaway.

    ``_end_process`` then ends the turn with TerminateJobObject, which spares a
    worker supervisor the turn's MCP server started with
    ``CREATE_BREAKAWAY_FROM_JOB`` (NF-2026-02423). Any job setup failure leaves
    no job attached, so teardown keeps the ppid tree kill.
    """
    handle = getattr(process, "_handle", None)
    if handle is None:
        return
    # ponytail: the CLI runs outside its job between Popen and
    # AssignProcessToJobObject (microseconds, before it can start a child);
    # spawn with CREATE_SUSPENDED and resume after the assign if a child
    # ever outruns that window.
    job = platform_io.attach_windows_breakaway_job(int(handle))
    if job is not None:
        setattr(process, _TURN_JOB_ATTR, job)

def _decode(raw: str) -> Mapping[str, Any] | None:
    """One stdout line as a JSON object; anything else is skipped, never fatal."""
    line = raw.strip()
    if not line:
        return None
    try:
        parsed = json.loads(line)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _reap(process: Any, *, timeout: float = REAP_TIMEOUT_SECONDS) -> int:
    """Wait at most ``timeout`` for an exit code; an unreapable child reports -1, never hangs."""
    try:
        return int(process.wait(timeout=timeout))
    except (subprocess.TimeoutExpired, OSError, ValueError, TypeError):
        return -1


def _native_tree_kill_only(*_args: Any, **_kwargs: Any) -> Any:
    """``terminate_process_tree``'s ``run`` seam once the root already exited.

    ``taskkill /T`` reports an exited root as gone and leaves its descendants
    running, so refusing to run it sends the facade straight to its native
    snapshot kill of every descendant (Windows only; POSIX signals the group).
    """
    raise OSError("manager_cli_root_exited")


def _release_turn_job(process: Any, *, grace_seconds: float | None = None) -> bool:
    """End the turn's Job once; False when the turn carries none (NF-2026-02423).

    The one place a turn's Job handle is closed. Its 0 marker means ended, so a later
    teardown never falls back to the ppid tree kill that reaches a breakaway supervisor.
    """
    job = getattr(process, _TURN_JOB_ATTR, None)
    if job is None:
        return False
    setattr(process, _TURN_JOB_ATTR, 0)
    if job:
        if grace_seconds is not None and 0 < grace_seconds < float("inf"):
            _reap(process, timeout=grace_seconds)  # let the root exit on its own first
        platform_io.terminate_windows_job(job)
    return True


def _end_process(process: Any, *, grace_seconds: float | None = None) -> None:
    """The one teardown every turn ending uses: end one CLI process tree, then reap.

    The tree is ended whether or not the direct child is still alive: a CLI
    that exited can leave grandchildren holding its stdout open. Every turn
    teardown -- silence window, exit grace, ``close()``, a consumer that
    stopped iterating -- goes through here. ``grace_seconds`` bounds the
    facade's graceful window; ``None`` keeps its default.

    A Windows turn that carries its Job (see ``_bind_turn_job``) is ended by
    TerminateJobObject instead of the ppid tree kill: a worker supervisor the
    turn's MCP server started with ``CREATE_BREAKAWAY_FROM_JOB`` has left the
    job but is still in the ppid tree, and must outlive the turn (NF-2026-02423).
    """
    if process is None:
        return
    if not _release_turn_job(process, grace_seconds=grace_seconds):
        pid = getattr(process, "pid", None)
        if isinstance(pid, int) and pid > 0:
            options: dict[str, Any] = {} if grace_seconds is None else {"timeout": grace_seconds}
            if process.poll() is not None and platform_io.is_windows():
                options["run"] = _native_tree_kill_only
            platform_io.terminate_process_tree(pid, **options)
    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            return
    _reap(process)


_LINES_END = object()  # the reader thread's end-of-stdout marker
_TURN_WAKE = object()  # close() wakes a turn waiting on its line queue


def _pump_lines(stream: Any, sink: queue.Queue[Any], stop: threading.Event) -> None:
    """Move the child's stdout lines into the turn's bounded queue, then mark the end.

    The turn reads the queue, never the pipe, so it can end at its silence or
    exit-grace deadline even while a lingering CLI holds stdout open. A full
    queue applies back pressure until the turn stops reading (``stop``).
    """

    def put(item: Any) -> bool:
        while not stop.is_set():
            try:
                sink.put(item, timeout=_PUMP_FULL_RECHECK_SECONDS)
                return True
            except queue.Full:
                continue
        return False

    try:
        for raw in stream or ():
            if not put(raw):
                return
    except (OSError, ValueError):
        pass
    put(_LINES_END)


class _TurnControl:
    """One turn's cancel flag and the line queue ``close()`` wakes."""

    def __init__(self) -> None:
        self.cancelled = threading.Event()
        self.lines: queue.Queue[Any] | None = None

    def cancel(self) -> None:
        """Called under the backend's ``_slot``; never blocks."""
        self.cancelled.set()
        if self.lines is not None:
            try:
                self.lines.put_nowait(_TURN_WAKE)
            except queue.Full:
                pass  # the turn checks ``cancelled`` before every line it takes


class _StderrTail:
    """Drain the child's stderr on its own thread, bounded to the last lines.

    A CLI that fills its stderr pipe while the turn is still reading stdout
    would otherwise block forever, so the drain never waits on the reader.
    """

    MAX_LINES = 40

    def __init__(self, stream: Any) -> None:
        self._lines: list[str] = []
        self._thread: threading.Thread | None = None
        if stream is None:
            return
        self._thread = threading.Thread(target=self._pump, args=(stream,), daemon=True)
        self._thread.start()

    def _pump(self, stream: Any) -> None:
        try:
            for line in stream:
                self._lines.append(line)
                del self._lines[: -self.MAX_LINES]
        except (OSError, ValueError):
            return

    def text(self) -> str:
        if self._thread is not None:
            self._thread.join(timeout=REAP_TIMEOUT_SECONDS)
        return "".join(self._lines)[-MAX_STDERR_CHARS:]


def _stream_user_line(message_uuid: str, text: str) -> str:
    """One stream-json user line for the CLI's stdin."""
    message = {"role": "user", "content": [{"type": "text", "text": text}]}
    return json.dumps({"type": "user", "uuid": message_uuid, "message": message}) + "\n"


_SUMMED_USAGE_COUNTS = ("input", "cache_read", "cache_write", "output")


def _add_usage(into: dict[str, int], result: Mapping[str, Any]) -> None:
    """Add a superseded ``turn_end``'s token counts to ``into`` (cost is never summed)."""
    usage = _mapping(_mapping(result.get("payload")).get("usage"))
    for key in _SUMMED_USAGE_COUNTS:
        into[key] = into.get(key, 0) + _count(usage.get(key))


def _with_carried(result: dict[str, Any], carried: Mapping[str, int]) -> dict[str, Any]:
    """The turn's final ``turn_end`` with the counts of the results it superseded added.

    Window, context fill and cost stay the final result's own: the cost is already the
    last cumulative total minus the turn's start, so adding the earlier ones would double it.
    """
    if not any(carried.values()):
        return result
    payload = dict(_mapping(result.get("payload")))
    usage = dict(_mapping(payload.get("usage")) or _usage(0, 0, 0, 0, 0, {}))
    for key in _SUMMED_USAGE_COUNTS:
        usage[key] = _count(usage.get(key)) + carried.get(key, 0)
    return {**result, "payload": {**payload, "usage": usage}}


class _LiveInput:
    """One claude process's stdin: its single feeder thread and the lines injected into the turn.

    Every write goes through the feeder (``None`` closes stdin), so no caller ever blocks on
    a full pipe. ``_lock`` is the one lock ``inject`` and the end-of-turn decision share.
    """

    def __init__(self, stdin: Any, first_line: str) -> None:
        self._stdin = stdin
        # Unbounded, but fed only by the first line and by ``inject``, itself capped.
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._lock = threading.Lock()
        self._pending: dict[str, Any] = {}
        self._accepting = True
        self._closed = False
        self._background = False
        self._lines.put(first_line)
        threading.Thread(target=self._feed, daemon=True).start()

    def _feed(self) -> None:
        broken = False
        while True:
            line = self._lines.get()
            if line is None:
                break
            if broken:
                continue
            try:
                self._stdin.write(line)
                self._stdin.flush()
            except (OSError, ValueError):
                broken = True  # the child is gone: drop what is left, wait for the close marker
        try:
            self._stdin.close()
        except (OSError, ValueError):
            pass

    def inject(self, message_uuid: str, text: str, event: Any) -> bool:
        with self._lock:
            if not self._accepting or len(self._pending) >= MAX_INJECTED_PENDING:
                return False
            self._pending[message_uuid] = event
            self._lines.put(_stream_user_line(message_uuid, text))
        return True

    def replayed(self, message_uuid: str) -> Any:
        """The event injected under ``message_uuid`` (once), or ``None`` for any other line."""
        with self._lock:
            return self._pending.pop(message_uuid, None)

    def set_background(self, tasks: Any) -> None:
        if isinstance(tasks, list):
            with self._lock:
                self._background = bool(tasks)

    def settle(self) -> bool:
        """Decide, under ``inject``'s lock, whether a real result ends the turn.

        It does when no injected line waits for its echo and no background job runs; the
        turn then stops accepting input in the same step.
        """
        with self._lock:
            if self._pending or self._background:
                return False
            self._accepting = False
            return True

    def shutdown(self) -> list[str]:
        """Stop accepting, close stdin once; return the uuids never replayed."""
        with self._lock:
            self._accepting = False
            left = list(self._pending)
            if not self._closed:
                self._closed = True
                self._lines.put(None)
        return left


class CliManagerBackend:
    """One manager conversation on one agentic CLI, one non-interactive turn at a time.

    ``start`` only records the brief: spawning is deferred to the first ``send``
    so a started-but-silent session costs nothing. Each ``send`` runs one turn
    and yields its events as the lines arrive; the first turn carries the brief
    with the message, and every later turn resumes the conversation id captured
    from the stream. ``timeout_seconds`` is a silence window: a turn that
    prints no stdout line for that long has its process
    killed and reports exactly one ``error`` event, as does a non-zero exit, and
    the backend stays closeable either way. After the provider's terminal event
    the silence window no longer applies: the CLI gets
    ``TERMINAL_EXIT_GRACE_SECONDS`` to exit, then its process tree is ended and
    the turn's own terminal event stands. Every teardown -- silence, exit grace,
    ``close()``, a consumer that stops iterating -- ends the whole process tree
    through :func:`_end_process`.
    """

    def __init__(
        self,
        backend_id: str,
        model: str,
        repo: Path | str,
        *,
        mcp_config_path: Path | str | None = None,
        timeout_seconds: float = DEFAULT_TURN_TIMEOUT_SECONDS,
        plan_builder: Callable[..., Any] = runtime_adapters.build_manager_command,
        spawn: Callable[..., Any] = _spawn_cli,
        extra_env: Mapping[str, str] | None = None,
    ) -> None:
        if backend_id not in MANAGER_BACKEND_IDS:
            raise ManagerLoopError(f"manager_backend_unsupported:{backend_id}")
        if mcp_config_path is not None and backend_id not in _MCP_CONFIG_FLAGS:
            raise ManagerLoopError(f"manager_backend_mcp_config_unsupported:{backend_id}")
        if not float(timeout_seconds) > 0:
            raise ValueError("timeout_seconds must be positive")
        self.backend_id = backend_id
        self.model = model
        self.repo = Path(repo)
        self.mcp_config_path = mcp_config_path
        self.timeout_seconds = float(timeout_seconds)
        self._plan_builder = plan_builder
        self._spawn = spawn
        # An empty mapping means "no seat bindings": inherit, never spawn
        # with a blank environment (a bare env kills the child in milliseconds
        # with no provider signal -- measured as worker_process_failure).
        self._extra_env = dict(extra_env) if extra_env else None
        self._brief = ""
        self._conversation_id = ""
        # NF-2026-03154: claude's cumulative total_cost_usd over this conversation. It
        # lives with the conversation id, so a new backend object starts at 0.
        self._cost_total = 0.0
        self.reasoning_level = ""
        # Stored image paths for the next turn only; the orchestrator sets them per send.
        self.images: tuple[str, ...] = ()
        # NF-2026-03188: the running turn's translator state, read by ``context_tokens``.
        self._context: TurnContext | None = None
        self._process: Any = None
        self._slot = threading.Lock()
        # The running turn's cancel control, set and cleared under ``_slot``.
        self._turn_control: _TurnControl | None = None
        # NF-2026-03172: the running claude turn's stdin feeder (under ``_slot``), and the
        # uuids the last turn's CLI never replayed.
        self._live: _LiveInput | None = None
        self._undelivered: list[str] = []
        # The last claude turn's ``--thinking-display`` state (thinking_display_state),
        # ``None`` for the other CLIs or before any claude turn ran.
        self.thinking_display: dict[str, Any] | None = None
    @property
    def conversation_id(self) -> str:
        """The provider conversation later turns resume, or ``""`` before the first turn."""
        return self._conversation_id

    def is_running(self) -> bool:
        """Whether this backend currently owns a live CLI process."""
        process = self._process
        return process is not None and process.poll() is None

    def start(self, brief: str) -> str:
        """Record ``brief`` as the first turn's preamble; do not spawn anything yet."""
        self._brief = str(brief or "")
        return f"cli:{self.backend_id}:{self.model}"

    def send(self, message: str) -> Iterator[dict[str, Any]]:
        """Run one CLI turn for ``message`` and yield its events while it runs.

        The turn's cancel control is registered here, before the first ``next()``,
        so a ``close()`` between ``send`` and the first iteration still stops it.
        """
        control = _TurnControl()
        self._undelivered = []
        with self._slot:
            self._turn_control = control
        return self._turn(str(message), control)

    def close(self) -> None:
        """End the running turn and its process tree; safe to call any number of times.

        The running turn's cancel flag is set under ``_slot``, so a close that lands
        before the process is assigned (the spawn window) or before the first event
        still ends that turn the moment its process exists, never at the silence window.
        """
        with self._slot:
            process, self._process = self._process, None
            if self._turn_control is not None:
                self._turn_control.cancel()
        _end_process(process, grace_seconds=CLOSE_GRACE_SECONDS)

    def argv_for(self, plan: Any) -> list[str]:
        """This turn's argv: the adapter plan, minus what a manager turn cannot keep."""
        dropped = _DROPPED_TOKENS.get(self.backend_id, frozenset())
        argv = [token for token in plan.argv if token not in dropped]
        # NF-2026-01384: opencode_cli runs the seat-declared reasoning variant,
        # but only when the provisioned seat config declares it for this model.
        if self.backend_id == "opencode_cli" and "--model" in argv[:-1]:
            at = argv.index("--model") + 1
            seat_config = (self._extra_env or {}).get(
                runtime_adapters.OPENCODE_WORKER_CONFIG_ENV, ""
            )
            argv[at] = runtime_adapters.opencode_manager_variant_model(
                argv[at], seat_config
            )
        flag = _MCP_CONFIG_FLAGS.get(self.backend_id)
        if flag is not None and self.mcp_config_path is not None:
            argv.extend((flag, str(self.mcp_config_path)))
        if self.backend_id == "claude_cli":
            # NF-2026-03172: every manager turn takes its input as stream-json lines, so a
            # message can join the running turn; the workers' shared adapter stays unchanged.
            argv.extend(CLAUDE_STREAM_INPUT_TOKENS)
        return resume_argv(self.backend_id, argv, self._conversation_id)

    def inject(self, message_uuid: str, text: str, event: Any) -> bool:
        """Queue ``text`` on the running claude turn's stdin; never blocks the caller.

        True only while the turn runs, still accepts input and its stdin is open. The turn
        yields ``event`` when the CLI echoes the line back (``--replay-user-messages``).
        """
        with self._slot:
            live, control = self._live, self._turn_control
            if live is None or control is None or control.cancelled.is_set():
                return False
        return live.inject(str(message_uuid), str(text), event)

    def undelivered(self) -> list[str]:
        """The uuids injected into the last turn that the CLI never replayed."""
        return list(self._undelivered)

    def context_tokens(self) -> int | None:
        """NF-2026-03188: the context the running turn's CURRENT model call holds, in tokens.

        Claude reports it with every assistant line (``TurnContext.last_usage``); ``None``
        before the first call, between turns and for a CLI that reports no per-call usage.
        """
        context = self._context
        return _call_tokens(context.last_usage) if context is not None else None

    def _turn(self, message: str, control: _TurnControl) -> Iterator[dict[str, Any]]:
        """One turn under the cancel control ``send`` registered for ``close()``."""
        try:
            yield from self._run_turn(message, control)
        finally:
            self._context = None
            with self._slot:
                if self._turn_control is control:
                    self._turn_control = None

    def _run_turn(
        self, message: str, control: _TurnControl, *, retried: bool = False
    ) -> Iterator[dict[str, Any]]:
        images, self.images = tuple(self.images), ()
        if images and self.backend_id == "opencode_cli":
            yield _turn_error("images", f"manager_images_unsupported:{self.backend_id}")
            return
        # codex splits an --image value on ',' (measured on codex-cli 0.159.3).
        if self.backend_id == "codex_cli" and any("," in path for path in images):
            yield _turn_error("images", f"manager_image_path_unsupported:{self.backend_id}")
            return
        if images and self.backend_id == "claude_cli":
            # Claude takes no image flag in print mode; its Read tool opens the files.
            message = message + "\n\n" + "\n".join(f"Attached image: {path}" for path in images)
        resuming = bool(self._conversation_id)
        prompt = message if resuming else f"{self._brief}\n\n{message}".strip()
        plan = self._plan_builder(self.backend_id, prompt, self.repo, model=self.model)
        if not getattr(plan, "launchable", False) or not plan.argv:
            yield _turn_error("launch_plan", plan.validation_reason or "plan_not_launchable")
            return
        if control.cancelled.is_set():
            yield _turn_error("stopped", TURN_STOPPED_DETAIL)
            return
        try:
            argv = self.argv_for(plan)
            identity = cli_identity(argv[0]) if self.backend_id == "claude_cli" else None
            self.thinking_display = thinking_display_state(identity) if identity is not None else None
            argv = apply_manager_stream_tokens(self.backend_id, argv, self.reasoning_level, identity)
            if images and self.backend_id == "codex_cli":
                # The attached --image=<path> form, before the positional prompt
                # (`-`): a bare `-i <path> -` swallows the `-` as one more image.
                argv = [*argv[:-1], *(f"--image={path}" for path in images), argv[-1]]
            cwd = plan.cwd
            stdin_text = getattr(plan, "stdin_text", None)
            stream_input = "--input-format" in argv
            if stream_input:
                # NF-2026-03172: the one line this turn opens with; the backend's feeder writes it.
                stdin_text = _stream_user_line(
                    str(uuid.uuid4()), prompt if stdin_text is None else str(stdin_text)
                )
            if self._extra_env is None:
                process = self._spawn(argv, cwd, stdin_text)
            else:
                process = self._spawn(argv, cwd, stdin_text, dict(self._extra_env))
        except OSError as exc:
            yield _turn_error("spawn", f"{type(exc).__name__}: {exc}")
            return
        lines: queue.Queue[Any] = queue.Queue(maxsize=MAX_PENDING_LINES)
        live: _LiveInput | None = None
        with self._slot:
            # A close() in the spawn window found no process; its flag is honored here.
            cancelled_at_spawn = control.cancelled.is_set()
            if not cancelled_at_spawn:
                self._process = process
                control.lines = lines
                if stream_input and getattr(process, "stdin", None) is not None:
                    live = self._live = _LiveInput(process.stdin, str(stdin_text))
        if cancelled_at_spawn:
            _end_process(process, grace_seconds=CLOSE_GRACE_SECONDS)
            yield _turn_error("stopped", TURN_STOPPED_DETAIL)
            return
        tail = _StderrTail(getattr(process, "stderr", None))
        stop_pump = threading.Event()
        threading.Thread(
            target=_pump_lines, args=(getattr(process, "stdout", None), lines, stop_pump), daemon=True
        ).start()
        context = self._context = TurnContext(cost_before=self._cost_total)
        # NF-2026-03172: token counts of the results a live turn held and then superseded.
        carried: dict[str, int] = {}
        ended = False
        held: dict[str, Any] | None = None
        # NF-2026-02424: a claude result that does not end the turn, held until one does.
        provisional: dict[str, Any] | None = None
        streamed = False
        # Why reading stopped: eof, expired (silence), lingered (past the exit grace
        # after the terminal event), exited (the root exited with no end event; see
        # below), cancelled (close()), or dropped (the consumer left).
        ending = "dropped"
        deadline = time.monotonic() + self.timeout_seconds
        # NF-2026-03367: a grandchild holding stdout must not hold a turn whose root exited.
        exited = False
        try:
            while True:
                if control.cancelled.is_set():
                    ending = "cancelled"
                    break
                if not ended and not exited and process.poll() is not None:
                    exited = True
                    deadline = time.monotonic() + _PROVIDER_EXIT_GRACE_SECONDS
                if exited and not ended and time.monotonic() >= deadline:
                    ending = "exited"
                    break
                slice_wait = min(max(0.0, deadline - time.monotonic()), _PROVIDER_POLL_SECONDS)
                try:
                    raw = lines.get(timeout=slice_wait)
                except queue.Empty:
                    if time.monotonic() < deadline:
                        continue
                    ending = "lingered" if ended else ("exited" if exited else "expired")
                    break
                if raw is _LINES_END:
                    ending = "cancelled" if control.cancelled.is_set() else "eof"
                    break
                if raw is _TURN_WAKE:
                    continue
                if not ended and not exited:
                    # A silence window until the terminal event; after it only the exit grace.
                    deadline = time.monotonic() + self.timeout_seconds
                event = _decode(raw)
                if event is None:
                    continue
                self._conversation_id = self._conversation_id or conversation_id_of(event)
                _maybe_record_claude_resolution(self.backend_id, self.model, self.repo, event)
                is_provisional = _provisional_claude_result(self.backend_id, event)
                if live is not None:
                    if event.get("type") == "system" and event.get("subtype") == "background_tasks_changed":
                        live.set_background(event.get("tasks"))
                    elif event.get("type") == "user" and event.get("isReplay") and not ended:
                        # NF-2026-03172: the CLI echoes a stdin line once it takes it up, so an
                        # injected message is recorded here, in stream order. The first prompt
                        # is never pending: its echo yields nothing.
                        injected = live.replayed(str(event.get("uuid") or ""))
                        if injected is not None:
                            streamed = True
                            yield injected
                            continue
                for translated in translate(self.backend_id, event, context):
                    if translated["type"] in TURN_TERMINAL_TYPES:
                        # NF-2026-01232: one turn is one terminal event; the provider's
                        # first report (Codex: error, then turn.failed) wins.
                        if ended:
                            continue
                        if translated["type"] == "turn_end" and (
                            is_provisional
                            or (live is not None and not live.settle())
                        ):
                            # NF-2026-02424 / NF-2026-03172: the turn goes on (an injected line is
                            # not answered yet, or a background job still runs); no exit grace,
                            # the silence window still applies, and a later terminal replaces it.
                            if provisional is not None:
                                _add_usage(carried, provisional)
                            provisional = translated
                            continue
                        if provisional is not None:
                            _add_usage(carried, provisional)
                        ended = True
                        provisional = None
                        streamed = True
                        deadline = time.monotonic() + TERMINAL_EXIT_GRACE_SECONDS
                        if live is not None:
                            live.shutdown()  # EOF on stdin lets the CLI exit by itself
                        if translated["type"] == "turn_end":
                            # A non-zero exit inside the exit grace replaces a clean end,
                            # never follows it; a CLI lingering past the grace does not.
                            held = _with_carried(translated, carried)
                            continue
                    streamed = True
                    yield translated
        finally:
            stop_pump.set()
            with self._slot:
                if self._process is process:
                    self._process = None
                if control.lines is lines:
                    control.lines = None
                if self._live is live:
                    self._live = None
            if live is not None:
                # NF-2026-03172: stdin closes whatever ended the turn; a line the CLI never
                # replayed is undelivered, and the caller runs it as a later turn.
                self._undelivered.extend(live.shutdown())
            code = -1
            if ending == "eof":
                wait = REAP_TIMEOUT_SECONDS
                if ended:
                    # A late EOF still gets a floor: an exit just after it is not lingering.
                    wait = max(CLOSE_GRACE_SECONDS, deadline - time.monotonic())
                code = _reap(process, timeout=wait)
                if code == -1 and ended:
                    ending = "lingered"
                elif code != -1:
                    # NF-2026-02423: a clean EOF ends only the turn's Job, never the ppid tree.
                    _release_turn_job(process)
            if ending == "cancelled":
                code = _reap(process)  # close() already ended this same tree; never twice
            elif ending != "eof" or code == -1:
                grace = None if ending == "expired" else CLOSE_GRACE_SECONDS
                _end_process(process, grace_seconds=grace)
                code = _reap(process)
            stderr = tail.text()
        if provisional is not None and not ended and ending in ("eof", "exited", "expired"):
            # NF-2026-02424: the turn closed holding only its provisional result, so
            # that result is its one terminal (a non-zero exit still replaces it).
            held = _with_carried(provisional, carried)
            if ending == "expired":
                ending = "lingered"
        if ended and held is None:
            return
        if ending == "cancelled" and held is None:
            yield _turn_error("stopped", TURN_STOPPED_DETAIL)
            return
        if (
            code != 0 and not streamed and ending in ("eof", "exited") and not retried
            and identity is not None and "--thinking-display" in argv
            and "unknown option" in stderr.lower() and "--thinking-display" in stderr
        ):
            # NF-2026-01353 / NF-2026-01977: retry once without the flag; the rejection
            # is remembered for this one binary only (images are already in message).
            record_thinking_display_rejection(identity)
            yield from self._run_turn(message, control, retried=True)
            return
        if ending == "expired":
            yield _turn_error("timeout", f"manager_turn_timeout_seconds={self.timeout_seconds:g}")
        elif held is not None and ending in ("lingered", "cancelled"):
            # A turn that closed with its own terminal event was delivered, whatever the exit code.
            self._commit_cost(context)
            yield self._closing(held)
        elif code != 0:
            outcome = runtime_adapters.classify_provider_outcome(exit_code=code, stderr=stderr)
            reason = str(outcome.get("reason") or f"exit_code={code}")
            # NF-2026-01232 / NF-2026-03367: the error text ends with the last stderr line.
            said = stderr.strip()
            room = MAX_ERROR_DETAIL_CHARS - len(reason) - 2
            yield _turn_error(
                str(outcome.get("outcome") or "worker_failed"),
                f"{reason}: {said[-room:]}" if said and room > 0 else reason,
            )
        elif held is not None:
            self._commit_cost(context)
            yield self._closing(held)
        else:
            # A clean exit that never reported its end still closes the turn once.
            for closing in flush(self.backend_id, context) or [_turn_end(None, context)]:
                yield self._closing(closing)

    def _commit_cost(self, context: TurnContext) -> None:
        """Carry this turn's cumulative cost to the next turn's difference.

        Only a turn that closes with its own terminal event commits: an error turn
        leaves ``_cost_total`` as it was, so its cost lands in the next turn.
        """
        if _cost_value(context.cost_total) is not None:
            self._cost_total = float(context.cost_total)

    def _closing(self, event: dict[str, Any]) -> dict[str, Any]:
        """A claude ``turn_end`` names a ``--thinking-display`` its binary rejected.

        An enabled flag is the default and stays implicit, so a turn_end payload
        is unchanged for it; ``self.thinking_display`` holds the full state.
        """
        state = self.thinking_display
        if state is None or state.get("state") != "rejected" or event.get("type") != "turn_end":
            return event
        payload = {**_mapping(event.get("payload")), "thinking_display": dict(self.thinking_display)}
        return {**event, "payload": payload}


# NF-2026-01454: one process-wide cache of the successful ``opencode models``
# listing.  The probe is a live gateway round trip (seconds), the manager
# picker asks per route candidate, and a failure stays uncached so a later
# retry can succeed.
_OPENCODE_MODELS_CACHE: list[str] | None = None
_OPENCODE_MODELS_CACHE_LOCK = threading.Lock()


def _set_opencode_models_cache(models: list[str]) -> None:
    global _OPENCODE_MODELS_CACHE
    with _OPENCODE_MODELS_CACHE_LOCK:
        _OPENCODE_MODELS_CACHE = list(models)


def _opencode_discovered_models() -> list[str]:
    """Bound ``opencode models`` probe; [] on any failure.

    Delegates to :func:`repo_policy._list_opencode_models`, the single
    owner of the probe/retry/last-known-good logic, instead of running its
    own subprocess.  The cache is only refreshed when that call both
    produced models and the shared probe record reports an ``ok`` state --
    a failed probe served from last-known-good or owner-config rows must
    not freeze the cache.
    """
    cached = _OPENCODE_MODELS_CACHE
    if cached is not None:
        return list(cached)
    try:
        resolution = runtime_adapters.resolve_executable(
            runtime_adapters.OPENCODE_CLI_ADAPTER
        )
    except Exception:  # noqa: BLE001 - discovery never raises into the picker
        return []
    executable = resolution.executable if resolution.ok else shutil.which("opencode")
    if not executable:
        return []
    from . import repo_policy

    repo_policy._OPENCODE_PROBE_LOCAL.record = None
    models = repo_policy._list_opencode_models(executable)
    record = getattr(repo_policy._OPENCODE_PROBE_LOCAL, "record", None)
    if models and isinstance(record, dict) and record.get("state") == "ok":
        _set_opencode_models_cache(models)
    return models


def cli_discovers_model(repo: Path | str, backend_id: str, model: str) -> bool:
    """Whether the CLI itself offers ``model`` (see :mod:`cli_model_discovery`).

    The Manager picker lists these discovered models, so a start the static
    workforce registry does not declare is still a model the CLI can run.
    """

    if backend_id == "codex_cli":
        return any(entry["model"] == model for entry in cli_model_discovery.codex_models())
    if backend_id == "claude_cli":
        return any(entry["model"] == model for entry in cli_model_discovery.claude_models(repo))
    if backend_id == "opencode_cli":
        return model in _opencode_discovered_models()
    return False
def manager_backend_factory(
    repo: Path | str,
    *,
    mcp_config_path: Path | str | None = None,
    declares_route: Callable[..., bool] = workforce_catalog.catalog_declares_route,
    seat_env_provider: Callable[[str, str], Mapping[str, str] | None] | None = None,
    **options: Any,
) -> Callable[[str, str], CliManagerBackend]:
    """The ``backend_factory`` :class:`~aiworkhub.manager_loop.ManagerOrchestrator` takes.

    ``backend_id`` is resolved against the three manager CLIs and then against
    the repository's existing workforce registry, so a backend the catalog does
    not declare for this model is refused rather than launched. Every refusal is
    a named :class:`~aiworkhub.manager_loop.ManagerLoopError`.

    ``seat_env_provider``, when given, is called as
    ``provider(backend_id, model)`` at build time and its mapping becomes the
    seat's child-process environment (seat MCP bindings); ``None`` inherits,
    preserving the pre-seat behavior exactly.
    """

    root = Path(repo)

    def build(backend_id: str, model: str) -> CliManagerBackend:
        if backend_id not in MANAGER_BACKEND_IDS:
            raise ManagerLoopError(f"manager_backend_unsupported:{backend_id}")
        if not declares_route(root, backend_id, model) and not cli_discovers_model(
            root, backend_id, model
        ):
            raise ManagerLoopError(f"manager_backend_unavailable:{backend_id}:{model}")
        extra_env = seat_env_provider(backend_id, model) if seat_env_provider is not None else None
        return CliManagerBackend(
            backend_id, model, root, mcp_config_path=mcp_config_path, extra_env=extra_env, **options
        )

    return build


MANAGER_SEAT_RUNTIME_DIRNAME = "manager-seat"


def _write_0600(path: Path, data: bytes) -> None:
    """Write ``data`` owner-only, refusing symlinks (worker MCP writer shape)."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    flags = os.O_CREAT | os.O_TRUNC | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.chmod(path, 0o600)


def provision_manager_seat_env(
    repo: Path | str,
    backend_id: str,
    *,
    python_executable: str, package_import_root: Path | str,
    model: str = "",
) -> dict[str, str]:
    """Seat MCP bindings for one manager backend: config files plus child env.

    The seat identity binding (``AIWORKHUB_MANAGER_SEAT_BACKEND`` and
    ``AIWORKHUB_MANAGER_SEAT_TOKEN``) is minted once per backend into a
    0600 token file under ``.aiworkhub/runtime/manager-seat/`` and reused on
    every later provision call, so the env token and the file always agree.
    ``claude_cli`` needs no config file: it loads the project's ``.mcp.json``
    ``AIWorkHub`` server with ``cwd=repo``, and Claude passes its environment
    into that stdio server, so it returns those two seat keys plus the pinned
    MCP surface. NF-2026-02352: every seat pins ``AIWORKHUB_MCP_SURFACE`` to
    the manager profile (server's own constants), so a seat spawned from the
    dashboard child (surface ``dashboard``, merged in by ``_spawn_cli``) never
    inherits the webview-only profile.
    ``codex_cli`` gets an isolated ``CODEX_HOME`` holding a manager
    ``config.toml`` (0600). ``opencode_cli`` gets the manager config through
    its config-content env (project config disabled). The embedded server env
    carries the repo binding plus the write gate (create needs it); launch is
    deliberately absent. Thread and episode identity is never written here:
    it flows from the launching gated child through process env inheritance,
    and a forged token fails closed against the 0600 seat token file.
    """
    # Imported lazily: server is the owner of the surface vocabulary and is
    # already loaded in the dashboard child that runs the manager loop.
    from . import server as _server

    if backend_id not in MANAGER_BACKEND_IDS:
        raise ManagerLoopError(f"manager_backend_unsupported:{backend_id}")
    root = Path(repo).resolve()
    seat_dir = root / ".aiworkhub" / "runtime" / MANAGER_SEAT_RUNTIME_DIRNAME
    token = _read_or_mint_manager_seat_token(seat_dir / f"seat-token-{backend_id}")
    surface = {_server.MCP_SURFACE_ENV: _server.MCP_SURFACE_MANAGER}
    server_env = {
        "AIWORKHUB_REPO": str(root),
        "AIWORKHUB_REPO_ROOT": str(root),
        "AIWORKHUB_ALLOW_WRITES": "1",
        "PYTHONPATH": str(package_import_root),
        "AIWORKHUB_MANAGER_SEAT_BACKEND": backend_id,
        "AIWORKHUB_MANAGER_SEAT_TOKEN": token,
        **surface,
    }
    if backend_id == "claude_cli":
        return {
            "AIWORKHUB_MANAGER_SEAT_BACKEND": backend_id,
            "AIWORKHUB_MANAGER_SEAT_TOKEN": token,
            **surface,
        }
    if backend_id == "codex_cli":
        codex_home = seat_dir / "codex-home"
        config_path = codex_home / "config.toml"
        toml_text = runtime_adapters.build_manager_codex_config_toml(
            python_executable=python_executable,
            launch_args=[],
            environment=server_env,
        )
        _write_0600(config_path, toml_text.encode("utf-8"))
        return {"CODEX_HOME": str(codex_home)}
    if backend_id == "opencode_cli":
        command = [python_executable, "-m", "aiworkhub.server"]
        config = runtime_adapters.build_opencode_manager_mcp_config(
            command, environment=server_env, model=model
        )
        return {
            runtime_adapters.OPENCODE_WORKER_CONFIG_ENV: (
                runtime_adapters.serialize_opencode_manager_config(config)
            ),
            runtime_adapters.OPENCODE_DISABLE_PROJECT_CONFIG_ENV: "1",
        }
    raise ManagerLoopError(f"manager_seat_mcp_unsupported:{backend_id}")


def _read_or_mint_manager_seat_token(token_path: Path) -> str:
    """Return the backend's seat token, minting a 0600 file on first use."""
    import secrets

    try:
        existing = token_path.read_text(encoding="utf-8").strip()
    except OSError:
        existing = ""
    if len(existing) == 64 and all(c in "0123456789abcdef" for c in existing):
        return existing
    token = secrets.token_hex(32)
    _write_0600(token_path, token.encode("utf-8"))
    return token
