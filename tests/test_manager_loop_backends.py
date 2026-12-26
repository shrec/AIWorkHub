"""RM-2026-00067 phase 1 card 2: the agentic-CLI backend behind ManagerBackend.

No real provider is reached. Every turn here is a real child process -- the
fake CLI script below, replaying a scripted provider stream through a pipe --
so streaming, the turn timeout, a non-zero exit and process termination are
exercised for real, while the argv the backend builds is recorded by an
injected spawn instead of being handed to ``claude``/``codex``/``opencode``.
"""

from __future__ import annotations

import inspect
import json
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator

import pytest

from aiworkhub import manager_loop as ml
from aiworkhub import manager_loop_backends as mlb
from aiworkhub import runtime_adapters, workforce_catalog
from conftest import wall_clock_scale

REPO_ID = "repo_manager_backend_fixture"
BRIEF_SOURCES: dict[str, Callable[[], Any]] = {
    "open_cards": lambda: "- [pending] CARD_A (release, fake)",
    "state": lambda: {"phase": "fixture"},
    "context": lambda: "no earlier turns",
    "rules": lambda: "Manager role:\n- fixture rule",
}

# A child process, not a stub: it writes JSONL to a pipe, flushes each line,
# can wait on a gate file to prove streaming, and chooses its exit code.
_FAKE_CLI = textwrap.dedent(
    """
    import json
    import os
    import sys
    import time

    with open(sys.argv[1], encoding="utf-8") as handle:
        config = json.loads(handle.read())
    counter = sys.argv[1] + ".turn"
    try:
        with open(counter, encoding="utf-8") as handle:
            index = int(handle.read())
    except (OSError, ValueError):
        index = 0
    with open(counter, "w", encoding="utf-8") as handle:
        handle.write(str(index + 1))
    turns = config["turns"]
    steps = turns[index] if index < len(turns) else turns[-1]
    for step in steps:
        if step == "@gate":
            deadline = time.monotonic() + 20
            while not os.path.exists(config["gate"]) and time.monotonic() < deadline:
                time.sleep(0.01)
        elif step == "@ready":
            with open(config["ready"], "w", encoding="utf-8") as ready:
                ready.write("ready")
        elif step == "@hang":
            time.sleep(30)
        elif isinstance(step, str) and step.startswith("@sleep:"):
            time.sleep(float(step[len("@sleep:"):]))
        elif isinstance(step, str) and step.startswith("@stderr:"):
            print(step[len("@stderr:"):], file=sys.stderr, flush=True)
        elif isinstance(step, str):
            print(step, flush=True)
        else:
            print(json.dumps(step), flush=True)
    sys.exit(int(config.get("exit", 0)))
    """
)

_ADAPTER_SHAPES: dict[str, Callable[[str, str], list[str]]] = {
    "claude_cli": lambda prompt, model: [
        "claude", "-p", prompt, "--output-format", "stream-json",
        "--no-session-persistence", "--model", model,
    ],
    "codex_cli": lambda prompt, model: ["codex", "exec", "--json", "--model", model, prompt],
    "opencode_cli": lambda prompt, model: [
        "opencode", "run", "--format", "json", "--model", model, prompt,
    ],
}


class FakeCli:
    """A scripted provider CLI: one recorded argv and one real child per turn."""

    def __init__(
        self,
        tmp_path: Path,
        turns: list[list[Any]],
        *,
        exit_code: int = 0,
        hold_spawn_until_ready: bool = False,
    ) -> None:
        self.root = tmp_path
        self.script = tmp_path / "fake_cli.py"
        self.script.write_text(_FAKE_CLI, encoding="utf-8")
        self.gate = tmp_path / "gate.open"
        self.ready = tmp_path / "ready.flag"
        self.hold_spawn_until_ready = hold_spawn_until_ready
        self.config = tmp_path / "fake_cli.json"
        self.config.write_text(
            json.dumps(
                {"turns": turns, "exit": exit_code, "gate": str(self.gate), "ready": str(self.ready)}
            ),
            encoding="utf-8",
        )
        self.prompts: list[str] = []
        self.argv_calls: list[list[str]] = []
        self.stdin_texts: list[str | None] = []
        self.children: list[Any] = []

    def plan_builder(self, backend_id: str, prompt: str, repo: Any, *, model: str = "") -> Any:
        self.prompts.append(prompt)
        return SimplePlan(_ADAPTER_SHAPES[backend_id](prompt, model), str(repo))

    def spawn(self, argv: Any, cwd: str | None, stdin_text: str | None = None) -> Any:
        self.argv_calls.append(list(argv))
        self.stdin_texts.append(stdin_text)
        child = subprocess.Popen(
            [sys.executable, str(self.script), str(self.config)],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self.children.append(child)
        if self.hold_spawn_until_ready:
            # Return only once the child's "@ready" step ran, i.e. every line
            # before it is already flushed into the stdout pipe.
            deadline = time.monotonic() + 60
            while not self.ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert self.ready.exists(), "the fake CLI never reached its @ready step"
        return child

    def open_gate(self) -> None:
        self.gate.write_text("go", encoding="utf-8")


class SimplePlan:
    """The launchable subset of RuntimeAdapterPlan this backend reads."""

    def __init__(self, argv: list[str], cwd: str, stdin_text: str | None = None) -> None:
        self.argv = argv
        self.cwd = cwd
        self.stdin_text = stdin_text
        self.launchable = True
        self.validation_reason = ""


def backend(fake: FakeCli, *, backend_id: str = "claude_cli", **options: Any) -> Any:
    return mlb.CliManagerBackend(
        backend_id,
        "fixture-model",
        fake.root,
        plan_builder=fake.plan_builder,
        spawn=fake.spawn,
        **options,
    )


def drain(events: Iterator[dict[str, Any]]) -> list[dict[str, Any]]:
    return list(events)


def kinds(events: list[dict[str, Any]]) -> list[str]:
    return [event["type"] for event in events]


def test_the_first_turn_carries_the_brief_and_the_next_resumes_the_captured_id(tmp_path: Path):
    fake = FakeCli(
        tmp_path,
        [
            [{"type": "system", "session_id": "conv-7"}, {"type": "result", "usage": {}}],
            [{"type": "result", "usage": {}}],
        ],
    )
    cli = backend(fake)
    assert cli.start("BRIEF-TEXT") == "cli:claude_cli:fixture-model"
    assert fake.argv_calls == [], "start must not spawn a process"

    drain(cli.send("first message"))
    assert fake.prompts[0].startswith("BRIEF-TEXT")
    assert "first message" in fake.prompts[0]
    assert "--resume" not in fake.argv_calls[0]
    assert mlb._CLAUDE_NO_PERSIST not in fake.argv_calls[0], "a manager turn must persist"
    assert cli.conversation_id == "conv-7"

    drain(cli.send("second message"))
    assert fake.prompts[1] == "second message", "the brief is sent once, not every turn"
    assert fake.argv_calls[1][:3] == ["claude", "--resume", "conv-7"]
    cli.close()


def test_a_claude_cli_turns_system_init_event_records_the_aliass_resolution(tmp_path: Path, monkeypatch):
    fake = FakeCli(
        tmp_path,
        [[
            {"type": "system", "subtype": "init", "session_id": "conv-1", "model": "claude-opus-5"},
            {"type": "result", "usage": {}},
        ]],
    )
    cli = mlb.CliManagerBackend(
        "claude_cli", "opus", fake.root, plan_builder=fake.plan_builder, spawn=fake.spawn,
    )
    recorded: list[tuple[Any, str, str]] = []
    monkeypatch.setattr(
        mlb.cli_model_discovery,
        "record_claude_resolution",
        lambda repo, alias, resolved: recorded.append((repo, alias, resolved)),
    )
    cli.start("brief")
    drain(cli.send("go"))

    assert recorded == [(fake.root, "opus", "claude-opus-5")]
    cli.close()


def test_a_record_claude_resolution_failure_never_fails_the_turn(tmp_path: Path, monkeypatch):
    fake = FakeCli(
        tmp_path,
        [[
            {"type": "system", "subtype": "init", "session_id": "conv-2", "model": "claude-opus-5"},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}},
            {"type": "result", "usage": {}},
        ]],
    )
    cli = mlb.CliManagerBackend(
        "claude_cli", "opus", fake.root, plan_builder=fake.plan_builder, spawn=fake.spawn,
    )

    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(mlb.cli_model_discovery, "record_claude_resolution", _boom)
    cli.start("brief")
    events = drain(cli.send("go"))

    assert kinds(events) == ["assistant_text", "turn_end"]
    cli.close()


@pytest.mark.parametrize(
    ("backend_id", "argv", "expected"),
    [
        ("claude_cli", ["claude", "-p", "ask"], ["claude", "--resume", "c1", "-p", "ask"]),
        ("codex_cli", ["codex", "exec", "--json"], ["codex", "exec", "resume", "c1", "--json"]),
        (
            "opencode_cli",
            ["opencode", "run", "--format"],
            ["opencode", "run", "--session", "c1", "--format"],
        ),
    ],
)
def test_resume_tokens_land_where_each_cli_grammar_requires(backend_id, argv, expected):
    assert mlb.resume_argv(backend_id, argv, "c1") == expected
    assert mlb.resume_argv(backend_id, argv, "") == argv, "the first turn never resumes"


def test_every_provider_event_maps_to_its_loop_event(tmp_path: Path):
    claude = [
        {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "thinking out loud"},
            {"type": "tool_use", "id": "t1", "name": "Read", "input": {"path": "a.py"}},
        ]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
        ]}},
        {"type": "result", "usage": {"input_tokens": 11, "output_tokens": 2}},
    ]
    fake = FakeCli(tmp_path, [claude])
    cli = backend(fake)
    cli.start("brief")
    events = drain(cli.send("go"))
    assert kinds(events) == ["assistant_text", "tool_call", "tool_result", "turn_end"]
    assert events[0]["payload"]["text"] == "thinking out loud"
    assert events[1]["payload"] == {"call_id": "t1", "name": "Read", "input": {"path": "a.py"}}
    assert events[2]["payload"] == {"call_id": "t1", "name": "Read", "output": "ok", "is_error": False}
    assert events[3]["payload"]["usage"] == {
        "input": 11, "cache_read": 0, "cache_write": 0, "output": 2,
        "context_window": None, "context_fill": None, "cost_usd": None,
        "raw": {"input_tokens": 11, "output_tokens": 2},
    }
    cli.close()


_SUMMARY = "This session is being continued from a previous conversation that ran out of context."


def test_claude_user_string_content_never_becomes_assistant_text(tmp_path: Path):
    # NF-2026-02329: the compaction summary arrives as a user line whose content is a string.
    claude = [
        {"type": "user", "message": {"role": "user", "content": _SUMMARY}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "real reply"}]}},
        {"type": "result", "usage": {"input_tokens": 3, "output_tokens": 1}},
    ]
    cli = backend(FakeCli(tmp_path, [claude]))
    cli.start("brief")
    events = drain(cli.send("go"))
    assert kinds(events) == ["assistant_text", "turn_end"]
    assert events[0]["payload"]["text"] == "real reply"
    assert _SUMMARY not in json.dumps(events)
    cli.close()


def test_claude_user_text_block_beside_a_tool_result_yields_only_the_tool_result(tmp_path: Path):
    claude = [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Read", "input": {"path": "a.py"}},
        ]}},
        {"type": "user", "message": {"content": [
            {"type": "text", "text": "[Request interrupted by user]"},
            {"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
        ]}},
        {"type": "result", "usage": {"input_tokens": 3, "output_tokens": 1}},
    ]
    cli = backend(FakeCli(tmp_path, [claude]))
    cli.start("brief")
    events = drain(cli.send("go"))
    assert kinds(events) == ["tool_call", "tool_result", "turn_end"]
    assert "Request interrupted" not in json.dumps(events)
    cli.close()


def test_claude_compact_boundary_translates_to_provider_compacted():
    context = mlb.TurnContext()
    boundary = {
        "type": "system", "subtype": "compact_boundary",
        "compact_metadata": {"trigger": "auto", "pre_tokens": 151234},
    }
    assert mlb._claude_events(boundary, context) == [
        {"type": "provider_compacted", "payload": {"trigger": "auto", "pre_tokens": 151234}},
    ]


@pytest.mark.parametrize("metadata", [None, {}, "junk", {"trigger": 7, "pre_tokens": "many"}, {"pre_tokens": True}])
def test_claude_compact_boundary_with_missing_metadata_does_not_raise(metadata):
    boundary: dict = {"type": "system", "subtype": "compact_boundary"}
    if metadata is not None:
        boundary["compact_metadata"] = metadata
    assert mlb._claude_events(boundary, mlb.TurnContext()) == [
        {"type": "provider_compacted", "payload": {"trigger": "", "pre_tokens": None}},
    ]


def test_codex_and_opencode_streams_map_to_the_same_loop_events():
    codex = [
        {"type": "item.completed", "item": {"type": "agent_message", "text": "codex reply"}},
        {"type": "item.started", "item": {"id": "c1", "type": "command_execution", "command": "ls"}},
        {"type": "item.completed", "item": {
            "id": "c1", "type": "command_execution", "command": "ls",
            "aggregated_output": "a\nb", "exit_code": 0,
        }},
        {"type": "turn.completed", "usage": {"input_tokens": 3}},
    ]
    translated = [event for raw in codex for event in mlb.translate("codex_cli", raw)]
    assert kinds(translated) == ["assistant_text", "command", "command", "turn_end"]
    assert translated[1]["payload"] == {
        "call_id": "c1", "command": "ls", "cwd": "", "status": "running",
        "exit_code": None, "output_tail": "", "output_bytes": 0,
    }
    assert translated[2]["payload"]["status"] == "completed"
    assert translated[2]["payload"]["output_tail"] == "a\nb"
    assert translated[3]["payload"]["usage"]["raw"] == {"input_tokens": 3}
    assert translated[3]["payload"]["usage"]["context_window"] is None

    opencode = [
        {"type": "text", "sessionID": "ses_1", "part": {"text": "opencode reply"}},
        {"type": "tool", "part": {"id": "o1", "tool": "bash", "state": {"status": "running", "input": {}}}},
        {"type": "tool", "part": {"id": "o1", "tool": "bash", "state": {"status": "completed", "output": "hi"}}},
        {"type": "step_finish", "tokens": {"input": 4, "output": 1}},
    ]
    context = mlb.TurnContext()
    translated = [event for raw in opencode for event in mlb.translate("opencode_cli", raw, context)]
    assert kinds(translated) == ["assistant_text", "command", "command"]
    translated.extend(mlb.flush("opencode_cli", context))
    assert kinds(translated) == ["assistant_text", "command", "command", "turn_end"]
    assert translated[3]["payload"]["usage"]["input"] == 4
    assert translated[3]["payload"]["usage"]["output"] == 1
    assert mlb.conversation_id_of(opencode[0]) == "ses_1"


def test_an_opencode_turn_through_the_backend_emits_exactly_one_summed_turn_end(tmp_path: Path):
    opencode = [
        {"type": "tool", "part": {
            "id": "s1", "tool": "bash",
            "state": {"status": "completed", "input": {"command": "git --version"}, "output": "git 2.40"},
        }},
        {"type": "step_finish", "part": {"tokens": {
            "input": 10, "output": 2, "reasoning": 0, "cache": {"read": 1, "write": 0},
        }}},
        {"type": "tool", "part": {
            "id": "s2", "tool": "write",
            "state": {
                "status": "completed", "input": {"path": "notes.txt", "content": "hi"},
                "output": "Created notes.txt",
            },
        }},
        {"type": "step_finish", "part": {"tokens": {
            "input": 20, "output": 3, "reasoning": 0, "cache": {"read": 2, "write": 0},
        }}},
        {"type": "text", "part": {"text": "done"}},
        {"type": "step_finish", "part": {"tokens": {
            "input": 5, "output": 1, "reasoning": 0, "cache": {"read": 0, "write": 0},
        }}},
    ]
    fake = FakeCli(tmp_path, [opencode])
    cli = backend(fake, backend_id="opencode_cli")
    cli.start("brief")
    events = drain(cli.send("go"))

    assert kinds(events) == ["command", "file_change", "assistant_text", "turn_end"]
    usage = events[-1]["payload"]["usage"]
    assert (usage["input"], usage["cache_read"], usage["output"]) == (35, 3, 6)
    assert usage["raw"] == {
        "steps": 3,
        "last": {"input": 5, "output": 1, "reasoning": 0, "cache": {"read": 0, "write": 0}},
    }
    cli.close()


_OPENCODE_STEP = {"type": "step_finish", "part": {"tokens": {"input": 10, "output": 2}}}


def test_a_non_zero_exit_opencode_turn_gets_no_turn_end_from_flush(tmp_path: Path):
    cli = backend(FakeCli(tmp_path, [[_OPENCODE_STEP]], exit_code=3), backend_id="opencode_cli")
    cli.start("brief")
    assert kinds(drain(cli.send("go"))) == ["error"]
    cli.close()


def test_an_opencode_turn_that_yielded_an_error_gets_no_turn_end_from_flush(tmp_path: Path):
    failed = [_OPENCODE_STEP, {"type": "error", "error": {"message": "boom"}}]
    cli = backend(FakeCli(tmp_path, [failed]), backend_id="opencode_cli")
    cli.start("brief")
    assert kinds(drain(cli.send("go"))) == ["error"]
    cli.close()


def test_model_reasoning_is_captured_not_dropped():
    claude = {
        "type": "assistant",
        "message": {"content": [{"type": "thinking", "thinking": "considering two options"}]},
    }
    assert mlb.translate("claude_cli", claude) == [
        {"type": "reasoning", "payload": {"text": "considering two options"}}
    ]
    assert mlb.translate("claude_cli", {
        "type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "  "}]},
    }) == [], "blank thinking records nothing"
    opencode = {"type": "reasoning", "part": {"text": "weighing the trade-off"}}
    assert mlb.translate("opencode_cli", opencode) == [
        {"type": "reasoning", "payload": {"text": "weighing the trade-off"}}
    ]


def test_a_provider_error_line_becomes_one_error_event():
    reported = {"type": "error", "error": {"name": "APIError", "data": {"statusCode": 429}}}
    assert mlb.translate("opencode_cli", reported) == [
        {"type": "error", "payload": {"source": "provider", "error": "APIError"}}
    ]
    flagged = {"type": "result", "is_error": True, "subtype": "error_during_execution"}
    assert mlb.translate("claude_cli", flagged)[0]["payload"]["error"] == "error_during_execution"


def _claude_failure(**fields):
    return mlb.translate("claude_cli", {"type": "result", "is_error": True, **fields})


def _claude_detail(**fields):
    (event,) = _claude_failure(**fields)
    return event["payload"]["error"]


def test_a_claude_failure_result_carries_its_text_rather_than_the_subtype_success():
    reason = "OAuth session expired and could not be refreshed"
    assert _claude_failure(subtype="success", result=reason) == [
        {"type": "error", "payload": {"source": "provider", "error": reason}}
    ]


def test_a_textless_claude_failure_is_provider_error_and_never_success():
    assert _claude_failure(subtype="success") == [
        {"type": "error", "payload": {"source": "provider", "error": "provider_error"}}
    ]
    assert _claude_detail(subtype=" Success ", result="  ") == "provider_error"


def test_a_string_error_wins_over_result_and_message_is_the_last_text_fallback():
    assert _claude_detail(error="rate_limited", result="ignored") == "rate_limited"
    assert _claude_failure(subtype="success", message="quota exhausted") == [
        {"type": "error", "payload": {"source": "provider", "error": "quota exhausted"}}
    ]
    assert _claude_detail(error=429, result="too many requests") == "too many requests"


def test_a_very_long_failure_result_is_clipped_by_the_existing_limit():
    long_text = "x" * (mlb.MAX_ERROR_DETAIL_CHARS + 500)
    assert _claude_detail(subtype="success", result=long_text) == long_text[
        : mlb.MAX_ERROR_DETAIL_CHARS
    ]


def test_a_successful_result_event_is_never_a_provider_error():
    succeeded = {"type": "result", "is_error": False, "subtype": "success", "result": "done"}
    events = mlb.translate("claude_cli", succeeded)
    assert events and all(event["type"] != "error" for event in events)


def test_an_unknown_line_is_skipped_and_never_crashes_the_turn(tmp_path: Path):
    fake = FakeCli(
        tmp_path,
        [[
            "this is not json at all",
            "[1, 2, 3]",
            {"type": "mystery", "shape": "unheard of"},
            "",
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "still here"}]}},
            {"type": "result"},
        ]],
    )
    cli = backend(fake)
    cli.start("brief")
    events = drain(cli.send("go"))
    assert kinds(events) == ["assistant_text", "turn_end"]
    assert events[1]["payload"] == {}, "no usage is reported, so none is claimed"
    cli.close()


def test_events_arrive_while_the_process_is_still_running(tmp_path: Path):
    fake = FakeCli(
        tmp_path,
        [[
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "early"}]}},
            "@gate",
            {"type": "result"},
        ]],
    )
    cli = backend(fake)
    cli.start("brief")
    stream = cli.send("go")

    first = next(stream)
    assert first["payload"]["text"] == "early"
    assert cli.is_running(), "the first event must arrive before the process exits"

    fake.open_gate()
    assert kinds(list(stream)) == ["turn_end"]
    assert not cli.is_running()
    cli.close()


def test_a_non_zero_exit_is_exactly_one_error_event_and_the_backend_still_closes(tmp_path: Path):
    fake = FakeCli(tmp_path, [[{"type": "result"}]], exit_code=3)
    cli = backend(fake)
    cli.start("brief")
    events = drain(cli.send("go"))

    errors = [event for event in events if event["type"] == "error"]
    assert len(errors) == 1
    assert errors[0]["payload"]["source"] == runtime_adapters.OUTCOME_WORKER_FAILED
    assert errors[0]["payload"]["error"]
    cli.close()
    assert not cli.is_running()


_CODEX_400 = "The 'gpt-5.3-codex' model is not supported when using Codex with a ChatGPT account."


def test_a_failed_codex_turn_is_one_error_carrying_the_providers_own_text(tmp_path: Path):
    # NF-2026-01232: the measured stream; before, a second generic worker_failed error followed.
    fake = FakeCli(tmp_path, [[
        {"type": "thread.started", "thread_id": "t-1"},
        {"type": "item.completed", "item": {"id": "w1", "type": "error", "message": "warning"}},
        {"type": "turn.started"},
        {"type": "error", "message": f"unexpected status 400 Bad Request: {_CODEX_400}"},
        {"type": "turn.failed", "error": {"message": f"unexpected status 400 Bad Request: {_CODEX_400}"}},
    ]], exit_code=1)
    cli = backend(fake, backend_id="codex_cli")
    cli.start("brief")

    events = drain(cli.send("go"))

    assert kinds(events) == ["error"]
    assert events[0]["payload"]["source"] == "provider"
    assert _CODEX_400 in events[0]["payload"]["error"]
    cli.close()


def test_a_codex_turn_failed_alone_and_an_error_object_carry_the_providers_message():
    failed = {"type": "turn.failed", "error": {"message": _CODEX_400}}
    assert mlb.translate("codex_cli", failed) == [
        {"type": "error", "payload": {"source": "provider", "error": _CODEX_400}}
    ]
    reported = {"type": "error", "error": {"name": "APIError", "data": {"message": "model gone", "statusCode": 400}}}
    assert mlb.translate("opencode_cli", reported)[0]["payload"]["error"] == "APIError: model gone"


def test_a_non_zero_exit_without_a_provider_error_carries_the_stderr_text(tmp_path: Path):
    fake = FakeCli(tmp_path, [["@stderr:Error: model not supported for this login"]], exit_code=2)
    cli = backend(fake, backend_id="codex_cli")
    cli.start("brief")

    (error,) = drain(cli.send("go"))

    assert error["payload"]["error"].endswith("Error: model not supported for this login")
    assert error["payload"]["error"].startswith("worker_process_failure_no_provider_refusal_signal: ")
    assert len(error["payload"]["error"]) <= mlb.MAX_ERROR_DETAIL_CHARS
    cli.close()


def test_a_turn_timeout_kills_the_process_and_reports_exactly_one_error(tmp_path: Path):
    # NF-2026-02337: the silence window opens when spawn returns, so a child
    # still importing Python under load could miss the 0.5 s window before its
    # first event. The fake now reports "@ready" once the text line is flushed
    # into the pipe and spawn returns only after that: the window opens with the
    # text already pending, and the hang that follows is what expires it.
    fake = FakeCli(
        tmp_path,
        [[
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "then stall"}]}},
            "@ready",
            "@hang",
        ]],
        hold_spawn_until_ready=True,
    )
    cli = backend(fake, timeout_seconds=0.5)
    cli.start("brief")
    events = drain(cli.send("go"))

    errors = [event for event in events if event["type"] == "error"]
    assert len(errors) == 1
    assert errors[0]["payload"]["source"] == "timeout"
    assert "manager_turn_timeout_seconds=0.5" == errors[0]["payload"]["error"]
    assert kinds(events) == ["assistant_text", "error"]
    assert not cli.is_running()
    assert [child.poll() is not None for child in fake.children] == [True]
    cli.close()


def test_a_first_event_later_than_the_window_reports_only_the_timeout(tmp_path: Path):
    # NF-2026-02337, forced ordering: the interleaving the test above used to
    # leave to the scheduler. The child's first event is later than the 0.5 s
    # silence window, so the window expires first and only the error is
    # reported -- one error, the process still killed.
    fake = FakeCli(
        tmp_path,
        [[
            "@sleep:2.0",
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "too late"}]}},
        ]],
    )
    cli = backend(fake, timeout_seconds=0.5)
    cli.start("brief")
    events = drain(cli.send("go"))

    assert kinds(events) == ["error"]
    assert events[0]["payload"]["source"] == "timeout"
    assert not cli.is_running()
    assert [child.poll() is not None for child in fake.children] == [True]
    cli.close()


def test_a_turn_streaming_past_the_timeout_in_total_is_not_killed(tmp_path: Path):
    def line(text: str) -> dict:
        return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}

    # The fake CLI's own start-up counts inside the first silence window, so a loaded
    # host stretches the window and the gaps by the same factor (ratio kept: total > window).
    scale = wall_clock_scale()
    gap = f"@sleep:{1.2 * scale:g}"
    fake = FakeCli(
        tmp_path,
        [[line("one"), gap, line("two"), gap, line("three"), gap, line("four")]],
    )
    cli = backend(fake, timeout_seconds=3.0 * scale)
    cli.start("brief")
    events = drain(cli.send("go"))

    assert not [event for event in events if event["type"] == "error"]
    assert kinds(events).count("assistant_text") == 4
    cli.close()


_TERMINAL_KINDS = {"turn_end", "error", "turn_stopped"}


def _terminals(events: list[dict[str, Any]]) -> list[str]:
    return [kind for kind in kinds(events) if kind in _TERMINAL_KINDS]


def test_a_result_followed_by_a_non_zero_exit_is_one_terminal_error_not_two(tmp_path: Path):
    fake = FakeCli(
        tmp_path,
        [[
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "done"}]}},
            {"type": "result", "usage": {}},
        ]],
        exit_code=3,
    )
    cli = backend(fake)
    cli.start("brief")

    events = drain(cli.send("go"))

    assert _terminals(events) == ["error"]
    assert kinds(events) == ["assistant_text", "error"]
    assert events[-1]["payload"]["source"] == runtime_adapters.OUTCOME_WORKER_FAILED
    cli.close()


def test_a_result_followed_by_a_stall_ends_the_turn_at_the_exit_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # The provider finished; a CLI that then stalls no longer holds the turn until
    # the silence window, so the clean end stands and the child is ended for real.
    monkeypatch.setattr(mlb, "TERMINAL_EXIT_GRACE_SECONDS", 0.3)
    fake = FakeCli(
        tmp_path,
        [[
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "done"}]}},
            {"type": "result", "usage": {}},
            "@hang",
        ]],
    )
    cli = backend(fake, timeout_seconds=60.0)
    cli.start("brief")

    began = time.monotonic()
    events = drain(cli.send("go"))

    assert time.monotonic() - began < 20.0
    assert _terminals(events) == ["turn_end"]
    assert kinds(events) == ["assistant_text", "turn_end"]
    assert not cli.is_running()
    assert fake.children[-1].poll() is not None, "the stalled child is ended, not leaked"
    cli.close()


def test_a_clean_result_and_a_clean_exit_are_one_turn_end(tmp_path: Path):
    fake = FakeCli(tmp_path, [[{"type": "result", "usage": {}}, {"type": "result", "usage": {}}]])
    cli = backend(fake)
    cli.start("brief")

    assert _terminals(drain(cli.send("go"))) == ["turn_end"]
    cli.close()


def test_a_stream_that_never_reports_its_end_still_closes_with_one_terminal(tmp_path: Path):
    fake = FakeCli(
        tmp_path,
        [[{"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}}]],
    )
    cli = backend(fake)
    cli.start("brief")

    events = drain(cli.send("go"))

    assert kinds(events) == ["assistant_text", "turn_end"]
    cli.close()


def test_close_kills_a_live_process_and_is_idempotent(tmp_path: Path):
    fake = FakeCli(
        tmp_path,
        [[
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "alive"}]}},
            "@hang",
        ]],
    )
    cli = backend(fake)
    cli.start("brief")
    stream = cli.send("go")
    assert next(stream)["payload"]["text"] == "alive"
    child = fake.children[-1]
    assert cli.is_running()

    cli.close()
    assert not cli.is_running()
    cli.close()
    cli.close()
    stream.close()
    deadline = time.monotonic() + 10
    while child.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert child.poll() is not None, "close must end the child, not leak it"


class _LingeringTree:
    """A fake CLI ``Popen``: replays its lines, then holds stdout open until its tree is ended.

    Nothing is launched; the patched platform facade (``tree_kills``) is the only
    thing that ends it, so each test proves the process TREE was ended.
    """

    _next_pid = 70000

    def __init__(self, lines: list[Any]) -> None:
        _LingeringTree._next_pid += 1
        self.pid = _LingeringTree._next_pid
        self.stderr = None
        self.returncode: int | None = None
        self.ended = threading.Event()
        self._lines = [line if isinstance(line, str) else json.dumps(line) for line in lines]
        self.stdout = self._stream()

    def _stream(self) -> Iterator[str]:
        for line in self._lines:
            yield line + "\n"
        self.ended.wait(30)

    def end(self, code: int) -> None:
        if self.returncode is None:
            self.returncode = code
        self.ended.set()

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if not self.ended.wait(timeout):
            raise subprocess.TimeoutExpired("fake-cli", timeout or 0)
        return int(self.returncode or 0)

    def kill(self) -> None:
        self.end(-9)


@pytest.fixture
def tree_kills(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Record every platform tree kill and end the matching fake tree."""
    trees: dict[int, _LingeringTree] = {}
    killed: list[int] = []

    def terminate(pid: int, **_options: Any) -> bool:
        killed.append(pid)
        if pid in trees:
            trees[pid].end(-15)
        return True

    def add(tree: _LingeringTree) -> _LingeringTree:
        trees[tree.pid] = tree
        return tree

    monkeypatch.setattr(mlb.platform_io, "terminate_process_tree", terminate)
    return SimpleNamespace(killed=killed, add=add)


def _fake_tree_backend(
    tmp_path: Path, tree: _LingeringTree, *, on_spawn: Callable[[], None] | None = None, **options: Any
) -> Any:
    def plan_builder(backend_id: str, prompt: str, repo: Any, *, model: str = "") -> Any:
        return SimplePlan(_ADAPTER_SHAPES[backend_id](prompt, model), str(repo))

    def spawn(argv: Any, cwd: str | None, stdin_text: str | None = None, env: Any = None) -> Any:
        if on_spawn is not None:
            on_spawn()
        return tree

    return mlb.CliManagerBackend(
        "claude_cli", "fixture-model", tmp_path, plan_builder=plan_builder, spawn=spawn, **options
    )


def _said(text: str) -> dict[str, Any]:
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def test_a_result_followed_by_a_lingering_exit_is_one_turn_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tree_kills: SimpleNamespace
):
    monkeypatch.setattr(mlb, "TERMINAL_EXIT_GRACE_SECONDS", 0.2)
    usage = {"input_tokens": 3, "output_tokens": 2}
    tree = tree_kills.add(_LingeringTree([_said("done"), {"type": "result", "usage": usage}]))
    cli = _fake_tree_backend(tmp_path, tree, timeout_seconds=5.0)
    cli.start("brief")

    began = time.monotonic()
    events = drain(cli.send("go"))

    assert time.monotonic() - began < 3.0, "the turn ends at the exit grace, not the silence window"
    assert kinds(events) == ["assistant_text", "turn_end"]
    assert events[-1]["payload"]["usage"]["input"] == 3
    assert tree_kills.killed == [tree.pid], "the lingering CLI's process tree is ended once"
    assert tree.poll() is not None
    assert not cli.is_running()


def test_close_before_the_first_event_ends_the_turn(tmp_path: Path, tree_kills: SimpleNamespace):
    # A stop in the spawn window: close() runs before the process is assigned.
    early = tree_kills.add(_LingeringTree([]))
    holder: dict[str, Any] = {}
    cli = _fake_tree_backend(tmp_path, early, on_spawn=lambda: holder["cli"].close(), timeout_seconds=5.0)
    holder["cli"] = cli
    cli.start("brief")

    began = time.monotonic()
    events = drain(cli.send("go"))

    assert time.monotonic() - began < 3.0
    assert events == [{"type": "error", "payload": {"source": "stopped", "error": mlb.TURN_STOPPED_DETAIL}}]
    assert tree_kills.killed == [early.pid]
    assert early.poll() is not None and not cli.is_running()

    # A stop after the process exists but before its first event (Claude's
    # system/init translates to nothing, so the loop never re-closes).
    quiet = tree_kills.add(_LingeringTree([{"type": "system", "subtype": "init", "session_id": "conv-q"}]))
    later = _fake_tree_backend(tmp_path, quiet, timeout_seconds=5.0)
    later.start("brief")
    stopper = threading.Timer(0.3, later.close)
    stopper.start()

    began = time.monotonic()
    try:
        events = drain(later.send("go"))
    finally:
        stopper.join()

    assert time.monotonic() - began < 3.0
    assert events == [{"type": "error", "payload": {"source": "stopped", "error": mlb.TURN_STOPPED_DETAIL}}]
    assert quiet.pid in tree_kills.killed
    assert quiet.poll() is not None and not later.is_running()


def test_a_dropped_stream_ends_the_process_tree(tmp_path: Path, tree_kills: SimpleNamespace):
    tree = tree_kills.add(_LingeringTree([_said("partial")]))
    cli = _fake_tree_backend(tmp_path, tree)
    cli.start("brief")
    stream = cli.send("go")
    assert next(stream)["type"] == "assistant_text"

    stream.close()  # the consumer stops iterating: the event cap, or a raise upstream

    assert tree_kills.killed == [tree.pid], "no CLI process survives a dropped stream"
    assert tree.poll() is not None
    assert not cli.is_running()


def test_end_process_ends_the_tree_even_after_the_direct_child_exited(tree_kills: SimpleNamespace):
    tree = tree_kills.add(_LingeringTree([]))
    tree.returncode = 0  # the direct child is gone; a grandchild may still hold its stdout

    mlb._end_process(tree)

    assert tree_kills.killed == [tree.pid]


def test_a_non_success_result_subtype_is_an_error():
    zero = {"input_tokens": 0, "output_tokens": 0}
    for subtype in ("error_during_execution", "error_max_turns"):
        failed = {"type": "result", "is_error": False, "subtype": subtype, "usage": zero}
        assert mlb.translate("claude_cli", failed) == [
            {"type": "error", "payload": {"source": "provider", "error": subtype}}
        ]
    succeeded = {"type": "result", "is_error": False, "subtype": "success", "usage": zero}
    assert "error" not in kinds(mlb.translate("claude_cli", succeeded))


class _LateExit(_LingeringTree):
    """Closes stdout late, then exits non-zero shortly after: an exit, not a linger."""

    def _stream(self) -> Iterator[str]:
        for line in self._lines:
            yield line + "\n"
        time.sleep(0.6)
        threading.Timer(0.6, self.end, args=(1,)).start()


def test_a_non_zero_exit_just_after_a_late_eof_still_replaces_the_clean_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tree_kills: SimpleNamespace
):
    monkeypatch.setattr(mlb, "TERMINAL_EXIT_GRACE_SECONDS", 1.0)
    usage = {"input_tokens": 1, "output_tokens": 1}
    tree = tree_kills.add(_LateExit([_said("done"), {"type": "result", "usage": usage}]))
    cli = _fake_tree_backend(tmp_path, tree, timeout_seconds=5.0)
    cli.start("brief")

    events = drain(cli.send("go"))

    assert _terminals(events) == ["error"]
    assert tree_kills.killed == [], "an exit just after a late EOF is not a lingering CLI"
    assert not cli.is_running()


def test_close_between_send_and_the_first_iteration_stops_the_turn(
    tmp_path: Path, tree_kills: SimpleNamespace
):
    tree = tree_kills.add(_LingeringTree([]))
    spawns: list[int] = []
    cli = _fake_tree_backend(tmp_path, tree, on_spawn=lambda: spawns.append(1), timeout_seconds=5.0)
    cli.start("brief")
    stream = cli.send("go")

    cli.close()
    began = time.monotonic()
    events = drain(stream)

    assert time.monotonic() - began < 3.0
    assert events == [{"type": "error", "payload": {"source": "stopped", "error": mlb.TURN_STOPPED_DETAIL}}]
    assert spawns == [], "a turn stopped before its first iteration never spawns"
    assert not cli.is_running()


def test_an_unlaunchable_plan_is_one_error_event_rather_than_a_launch(tmp_path: Path):
    cli = mlb.CliManagerBackend("claude_cli", "fixture-model", tmp_path / "does-not-exist")
    cli.start("brief")
    events = drain(cli.send("go"))
    assert len(events) == 1
    assert events[0]["type"] == "error"
    assert events[0]["payload"]["source"] == "launch_plan"
    assert events[0]["payload"]["error"], "the refusal must name its reason"
    cli.close()


def test_cli_manager_backend_feeds_stdin_text_to_spawn(tmp_path: Path):
    """NF-2026-00042: a plan's stdin_text reaches the spawn seam, not the argv."""
    fake = FakeCli(tmp_path, [[{"type": "result"}]])

    def plan_builder(backend_id: str, prompt: str, repo: Any, *, model: str = "") -> Any:
        return SimplePlan(["claude", "-p"], str(repo), stdin_text=prompt)

    cli = mlb.CliManagerBackend(
        "claude_cli",
        "fixture-model",
        fake.root,
        plan_builder=plan_builder,
        spawn=fake.spawn,
    )
    cli.start("brief")
    drain(cli.send("go"))
    cli.close()

    # NF-2026-03172: a claude plan's stdin is that text as one stream-json user line.
    assert len(fake.stdin_texts) == 1 and fake.stdin_texts[0].endswith("\n")
    line = json.loads(fake.stdin_texts[0])
    assert line["type"] == "user" and line["uuid"]
    assert line["message"]["content"] == [{"type": "text", "text": "brief\n\ngo"}]

def test_the_production_spawn_and_kill_path_runs_for_real():
    """``_spawn_cli`` and ``_end_process`` are what ships, so they are exercised here."""
    argv = [sys.executable, "-c", 'import time; print("{}", flush=True); time.sleep(30)']
    child = mlb._spawn_cli(argv, None)
    try:
        assert child.stdout.readline().strip() == "{}"
        assert child.poll() is None
        mlb._end_process(child)
        assert child.poll() is not None, "the platform kill facade must end the tree"
    finally:
        mlb._end_process(child)


def test_the_mcp_config_is_wired_only_where_this_repository_has_a_verified_flag(tmp_path: Path):
    fake = FakeCli(tmp_path, [[{"type": "result"}]])
    cli = backend(fake, mcp_config_path=tmp_path / "mcp.json")
    argv = cli.argv_for(SimplePlan(["claude", "-p", "ask"], str(tmp_path)))
    # NF-2026-03172: the stream-input flags close a claude argv, after the mcp wiring.
    assert argv[-3:] == list(mlb.CLAUDE_STREAM_INPUT_TOKENS)
    assert argv[-5:-3] == ["--mcp-config", str(tmp_path / "mcp.json")]

    with pytest.raises(ml.ManagerLoopError) as refused:
        mlb.CliManagerBackend("codex_cli", "m", tmp_path, mcp_config_path=tmp_path / "mcp.json")
    assert "manager_backend_mcp_config_unsupported:codex_cli" in str(refused.value)


def test_the_factory_resolves_the_three_manager_clis_through_the_registry(tmp_path: Path):
    asked: list[tuple[str, str]] = []

    def declares(root: Any, backend_id: str, model: str) -> bool:
        asked.append((backend_id, model))
        return True

    build = mlb.manager_backend_factory(tmp_path, declares_route=declares)
    for backend_id in mlb.MANAGER_BACKEND_IDS:
        made = build(backend_id, "fixture-model")
        assert isinstance(made, mlb.CliManagerBackend)
        assert isinstance(made, ml.ManagerBackend), "it must satisfy the loop's protocol"
        assert made.backend_id == backend_id
    assert asked == [(backend_id, "fixture-model") for backend_id in mlb.MANAGER_BACKEND_IDS]
    assert set(mlb.MANAGER_BACKEND_IDS) <= set(runtime_adapters.SUPPORTED_ADAPTERS)


@pytest.mark.parametrize("backend_id", ["vscode_lm", "grok_kilo_cli", "", "claude"])
def test_the_factory_refuses_an_unknown_backend_with_the_named_error(tmp_path: Path, backend_id):
    build = mlb.manager_backend_factory(tmp_path, declares_route=lambda *_: True)
    with pytest.raises(ml.ManagerLoopError) as refused:
        build(backend_id, "fixture-model")
    assert str(refused.value) == f"manager_backend_unsupported:{backend_id}"


def test_the_factory_refuses_a_backend_the_registry_does_not_declare(tmp_path: Path):
    build = mlb.manager_backend_factory(tmp_path, declares_route=lambda *_: False)
    with pytest.raises(ml.ManagerLoopError) as refused:
        build("claude_cli", "disabled-model")
    assert str(refused.value) == "manager_backend_unavailable:claude_cli:disabled-model"


def test_production_defaults_are_the_existing_repository_helpers():
    """The reuse this card is for, pinned: a respelling here would be caught."""
    signature = inspect.signature(mlb.CliManagerBackend.__init__)
    assert signature.parameters["plan_builder"].default is runtime_adapters.build_manager_command
    assert signature.parameters["spawn"].default is mlb._spawn_cli
    factory_signature = inspect.signature(mlb.manager_backend_factory)
    assert (
        factory_signature.parameters["declares_route"].default
        is workforce_catalog.catalog_declares_route
    )


def test_the_orchestrator_drives_the_cli_backend_end_to_end(tmp_path: Path):
    reply = {"type": "assistant", "message": {"content": [{"type": "text", "text": "turn one"}]}}
    second = {"type": "assistant", "message": {"content": [{"type": "text", "text": "turn two"}]}}
    handoff = {
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": "done: two turns\nopen: -\nnext: -"}]},
    }
    fake = FakeCli(
        tmp_path,
        [
            [{"type": "system", "session_id": "conv-e2e"}, reply, {"type": "result", "usage": {}}],
            [second, {"type": "result", "usage": {}}],
            [handoff, {"type": "result", "usage": {}}],
        ],
    )
    store = ml.SessionStore(tmp_path / "manager_loop", REPO_ID)
    writes: list[dict[str, Any]] = []

    def writer(**fields: Any) -> dict[str, Any]:
        writes.append(dict(fields))
        return {"ok": True, "document_id": "doc-1"}

    orchestrator = ml.ManagerOrchestrator(
        store,
        backend_factory=mlb.manager_backend_factory(
            tmp_path,
            declares_route=lambda *_: True,
            plan_builder=fake.plan_builder,
            spawn=fake.spawn,
            timeout_seconds=30,
        ),
        brief_builder=ml.BriefBuilder(max_bytes=4096, **BRIEF_SOURCES),
        event_writer=writer,
        session_writer=writer,
    )
    session = orchestrator.start("claude_cli", "fixture-model")
    assert session.backend_id == "claude_cli"

    first = orchestrator.send("what is open?")
    assert first["ok"] is True
    assert first["reply"] == "turn one"
    assert "turn_end" in kinds(first["events"])

    follow_up = orchestrator.send("and now?")
    assert follow_up["reply"] == "turn two"
    assert follow_up["turn"] == 2
    assert fake.argv_calls[1][:3] == ["claude", "--resume", "conv-e2e"]
    assert fake.prompts[0].startswith("## handoff"), "the first turn carries the built brief"

    rotation = orchestrator.rotate("card complete")
    assert rotation["mechanical"] is False
    assert rotation["session"].status == "closed"
    assert "done: two turns" in store.read_handoff(session.session_id)
    assert orchestrator.session is None
    assert [item.status for item in store.sessions()] == ["closed"]
    assert len(fake.argv_calls) == 3, "start, two turns and the handoff ran one CLI turn each"
    assert all(child.poll() is not None for child in fake.children), "no turn leaked a child"
    orchestrator.close()


def test_a_compacted_claude_turn_keeps_the_summary_out_of_the_reply_and_rotates(tmp_path: Path):
    # NF-2026-02329: end to end through the real translator and a fake CLI process.
    compacted = [
        {"type": "system", "session_id": "conv-c"},
        {"type": "system", "subtype": "compact_boundary", "compact_metadata": {"trigger": "auto", "pre_tokens": 9}},
        {"type": "user", "message": {"role": "user", "content": _SUMMARY}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "after compaction"}]}},
        {"type": "result", "usage": {"input_tokens": 5, "output_tokens": 2}},
    ]
    handoff = {"type": "assistant", "message": {"content": [{"type": "text", "text": "done: x\nopen: -\nnext: -"}]}}
    fake = FakeCli(tmp_path, [compacted, [handoff, {"type": "result", "usage": {}}]])
    store = ml.SessionStore(tmp_path / "manager_loop", REPO_ID)
    writes: list[dict[str, Any]] = []

    def writer(**fields: Any) -> dict[str, Any]:
        writes.append(dict(fields))
        return {"ok": True, "document_id": "doc-1"}

    orchestrator = ml.ManagerOrchestrator(
        store,
        backend_factory=mlb.manager_backend_factory(
            tmp_path,
            declares_route=lambda *_: True,
            plan_builder=fake.plan_builder,
            spawn=fake.spawn,
            timeout_seconds=30,
        ),
        brief_builder=ml.BriefBuilder(max_bytes=4096, **BRIEF_SOURCES),
        event_writer=writer,
        session_writer=writer,
    )
    session = orchestrator.start("claude_cli", "fixture-model")

    result = orchestrator.send("go on")

    assert result["reply"] == "after compaction"
    assert "provider_compacted" in kinds(result["events"])
    turn_writes = [w for w in writes if w.get("event_type") == ml.TURN_EVENT_TYPE]
    assert turn_writes and all(_SUMMARY not in str(w.get("content")) for w in turn_writes)
    assert all(_SUMMARY not in str(w.get("assistant_text")) for w in turn_writes)
    assert result["rotation_basis"] == "provider_compaction"
    assert result["rotation"] is not None
    assert result["rotation"]["session"].session_id == session.session_id
    assert len(fake.argv_calls) == 3, "the compacted turn, its handoff and the successor's continue turn ran one CLI turn each"
    continue_argv = fake.argv_calls[2]
    # The successor's first turn carries its built brief, then the continue message.
    prompt = continue_argv[continue_argv.index("-p") + 1]
    assert prompt.count("Continue after rotation for provider_compaction. The ") == 1
    assert not any("Continue after rotation" in argv[argv.index("-p") + 1] for argv in fake.argv_calls[:2])
    assert all(child.poll() is not None for child in fake.children), "no turn leaked a child"


def test_the_factory_accepts_a_model_the_cli_itself_discovers(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        mlb.cli_model_discovery,
        "codex_models",
        lambda: [{"model": "gpt-6-astra", "label": "GPT-6-Astra", "priority": 1}],
    )
    build = mlb.manager_backend_factory(tmp_path, declares_route=lambda *_a: False)

    assert build("codex_cli", "gpt-6-astra").model == "gpt-6-astra"
    assert build("claude_cli", "fable").model == "fable"
    with pytest.raises(mlb.ManagerLoopError, match="manager_backend_unavailable:codex_cli:gpt-0"):
        build("codex_cli", "gpt-0")


def test_the_factory_accepts_an_opencode_model_the_cli_itself_lists(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        mlb, "_opencode_discovered_models", lambda: ["opencode-go/muse-spark-1.3-contributor"]
    )
    build = mlb.manager_backend_factory(tmp_path, declares_route=lambda *_a: False)

    assert build("opencode_cli", "opencode-go/muse-spark-1.3-contributor").model == \
        "opencode-go/muse-spark-1.3-contributor"
    with pytest.raises(mlb.ManagerLoopError, match="manager_backend_unavailable:opencode_cli:x/y"):
        build("opencode_cli", "x/y")


def test_opencode_discovery_failure_refuses_by_name_not_silently(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(mlb, "_opencode_discovered_models", lambda: [])
    build = mlb.manager_backend_factory(tmp_path, declares_route=lambda *_a: False)

    with pytest.raises(mlb.ManagerLoopError, match="manager_backend_unavailable:opencode_cli"):
        build("opencode_cli", "opencode-go/muse-spark-1.3-contributor")


def test_opencode_discovered_models_delegates_to_repo_policy(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(mlb, "_OPENCODE_MODELS_CACHE", None)
    from aiworkhub import repo_policy

    monkeypatch.setattr(
        mlb.runtime_adapters,
        "resolve_executable",
        lambda adapter: SimpleNamespace(ok=True, executable="opencode"),
    )

    calls = []

    def fake_list(executable):
        calls.append(executable)
        repo_policy._OPENCODE_PROBE_LOCAL.record = {"state": "ok", "count": 1}
        return ["opencode-go/m1"]

    monkeypatch.setattr(repo_policy, "_list_opencode_models", fake_list)

    result = mlb._opencode_discovered_models()

    assert result == ["opencode-go/m1"]
    assert calls == ["opencode"]
    assert mlb._OPENCODE_MODELS_CACHE == ["opencode-go/m1"]


def test_opencode_discovered_models_no_cache_on_failed_probe(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(mlb, "_OPENCODE_MODELS_CACHE", None)
    from aiworkhub import repo_policy

    monkeypatch.setattr(
        mlb.runtime_adapters,
        "resolve_executable",
        lambda adapter: SimpleNamespace(ok=True, executable="opencode"),
    )

    def fake_list(executable):
        repo_policy._OPENCODE_PROBE_LOCAL.record = {"state": "failed", "reason": "timeout"}
        return ["omniroute/m1"]

    monkeypatch.setattr(repo_policy, "_list_opencode_models", fake_list)

    result = mlb._opencode_discovered_models()

    assert result == ["omniroute/m1"]
    assert mlb._OPENCODE_MODELS_CACHE is None


def test_codex_images_ride_as_attached_image_flags_before_the_prompt_on_fresh_and_resumed_turns(
    tmp_path: Path,
):
    fake = FakeCli(tmp_path, [[{"type": "thread.started", "thread_id": "th-1"}], []])
    cli = backend(fake, backend_id="codex_cli")
    first, second = str(tmp_path / "a.png"), str(tmp_path / "b.gif")

    cli.images = (first, second)
    drain(cli.send("look at these"))
    cli.images = (second,)
    drain(cli.send("and this"))
    drain(cli.send("no images"))

    # Measured on codex-cli 0.159.3: `-i <path> -` swallows the stdin `-` as one
    # more image; only the attached `--image=<path>` form leaves it the prompt.
    assert fake.argv_calls[0][-3:] == [f"--image={first}", f"--image={second}", "look at these"]
    assert fake.argv_calls[1][:4] == ["codex", "exec", "resume", "th-1"]
    assert fake.argv_calls[1][-2:] == [f"--image={second}", "and this"]
    assert not any(token.startswith("--image") for token in fake.argv_calls[2])
    assert fake.prompts == ["look at these", "and this", "no images"]


def test_a_codex_image_path_with_a_comma_is_refused_rather_than_split(tmp_path: Path):
    fake = FakeCli(tmp_path, [[]])
    cli = backend(fake, backend_id="codex_cli")
    cli.images = (str(tmp_path / "a,b.png"),)

    events = drain(cli.send("look"))
    assert events == [
        {"type": "error", "payload": {"source": "images", "error": "manager_image_path_unsupported:codex_cli"}}
    ]
    assert fake.argv_calls == []


def test_claude_images_are_named_in_the_turn_text_for_its_read_tool(tmp_path: Path):
    fake = FakeCli(tmp_path, [[{"type": "result", "usage": {}}]])
    cli = backend(fake)
    path = str(tmp_path / "a.png")
    cli.images = (path,)

    drain(cli.send("what is on screen"))
    drain(cli.send("follow up"))
    assert fake.prompts[0].endswith(f"what is on screen\n\nAttached image: {path}")
    assert fake.prompts[1] == "follow up"


def test_opencode_refuses_images_by_name_before_spawning(tmp_path: Path):
    fake = FakeCli(tmp_path, [[]])
    cli = backend(fake, backend_id="opencode_cli")
    cli.images = (str(tmp_path / "a.png"),)

    events = drain(cli.send("look"))
    assert events == [
        {"type": "error", "payload": {"source": "images", "error": "manager_images_unsupported:opencode_cli"}}
    ]
    assert fake.argv_calls == []


def test_codex_resume_argv_uses_only_the_flags_exec_resume_accepts():
    first = ["codex", "exec", "--json", "-s", "workspace-write", "-C", "D:\repo", "--model", "m", "-"]

    assert mlb.resume_argv("codex_cli", first, "") == first
    assert mlb.resume_argv("codex_cli", first, "tid-1") == [
        "codex", "exec", "resume", "tid-1", "--json",
        "-c", 'sandbox_mode="workspace-write"', "--model", "m", "-",
    ]


def test_a_codex_manager_turn_keeps_its_session_for_resume(tmp_path: Path):
    backend = mlb.CliManagerBackend("codex_cli", "m", tmp_path)
    plan = type("Plan", (), {"argv": ["codex", "exec", "--json", "--ephemeral", "-"]})()

    assert "--ephemeral" not in backend.argv_for(plan)


def test_codex_seat_env_keeps_codex_home_and_embeds_seat_token_in_toml(tmp_path, monkeypatch):
    import os
    from pathlib import Path
    # NF-2026-01383: CODEX_HOME stays the only env key; the token rides in config.toml.

    from aiworkhub.manager_loop_backends import provision_manager_seat_env

    env = provision_manager_seat_env(
        tmp_path,
        "codex_cli",
        python_executable="python",
        package_import_root="src",
    )
    assert set(env) == {"CODEX_HOME"}
    codex_home = Path(env["CODEX_HOME"])
    config_text = (codex_home / "config.toml").read_text(encoding="utf-8")
    assert "AIWORKHUB_MANAGER_SEAT_BACKEND" in config_text
    assert "AIWORKHUB_MANAGER_SEAT_TOKEN" in config_text
    seat_token_file = (
        Path(tmp_path)
        / ".aiworkhub"
        / "runtime"
        / "manager-seat"
        / "seat-token-codex_cli"
    )
    assert seat_token_file.exists()
    if hasattr(os, "geteuid"):
        assert seat_token_file.stat().st_mode & 0o777 == 0o600


def test_claude_seat_env_returns_the_two_seat_keys_and_the_manager_surface_reusing_one_token(tmp_path):
    from pathlib import Path

    from aiworkhub import server
    from aiworkhub.manager_loop_backends import provision_manager_seat_env

    first = provision_manager_seat_env(
        tmp_path,
        "claude_cli",
        python_executable="python",
        package_import_root="src",
    )
    # NF-2026-02352: the seat pins the manager MCP profile instead of inheriting one.
    assert set(first) == {
        "AIWORKHUB_MANAGER_SEAT_BACKEND",
        "AIWORKHUB_MANAGER_SEAT_TOKEN",
        server.MCP_SURFACE_ENV,
    }
    assert first[server.MCP_SURFACE_ENV] == server.MCP_SURFACE_MANAGER
    assert first["AIWORKHUB_MANAGER_SEAT_BACKEND"] == "claude_cli"
    second = provision_manager_seat_env(
        tmp_path,
        "claude_cli",
        python_executable="python",
        package_import_root="src",
    )
    assert second == first
    seat_token_file = (
        Path(tmp_path)
        / ".aiworkhub"
        / "runtime"
        / "manager-seat"
        / "seat-token-claude_cli"
    )
    assert seat_token_file.read_text(encoding="utf-8").strip() == first[
        "AIWORKHUB_MANAGER_SEAT_TOKEN"
    ]


def test_opencode_seat_env_carries_both_seat_keys(tmp_path):
    from aiworkhub import runtime_adapters
    from aiworkhub.manager_loop_backends import provision_manager_seat_env

    env = provision_manager_seat_env(
        tmp_path,
        "opencode_cli",
        python_executable="python",
        package_import_root="src",
    )
    config_text = env[runtime_adapters.OPENCODE_WORKER_CONFIG_ENV]
    assert "AIWORKHUB_MANAGER_SEAT_BACKEND" in config_text
    assert "AIWORKHUB_MANAGER_SEAT_TOKEN" in config_text


def test_opencode_manager_turn_selects_the_seat_reasoning_variant(tmp_path):
    model = "opencode-go/muse-1.3"
    env = mlb.provision_manager_seat_env(
        tmp_path,
        "opencode_cli",
        python_executable="python",
        package_import_root="src",
        model=model,
    )
    assert '"aiworkhub"' in env[runtime_adapters.OPENCODE_WORKER_CONFIG_ENV]
    plan = SimplePlan(
        ["opencode", "run", "--format", "json", "--model", model, "ask"],
        str(tmp_path),
    )
    with_variant = mlb.CliManagerBackend(
        "opencode_cli", model, tmp_path, extra_env=env
    ).argv_for(plan)
    at = with_variant.index("--model") + 1
    assert with_variant[at] == f"{model}#aiworkhub"
    without_env = mlb.CliManagerBackend(
        "opencode_cli", model, tmp_path
    ).argv_for(plan)
    at = without_env.index("--model") + 1
    assert without_env[at] == model


def test_factory_provisions_seat_env_per_backend_at_build_time(tmp_path: Path):
    seen: list[tuple[str, str]] = []

    def provider(backend_id: str, model: str) -> dict[str, str]:
        seen.append((backend_id, model))
        return {"SEAT_BINDING": f"{backend_id}/{model}"}

    build = mlb.manager_backend_factory(
        tmp_path,
        declares_route=lambda *_a: True,
        seat_env_provider=provider,
    )
    backend = build("codex_cli", "m")

    assert seen == [("codex_cli", "m")]
    assert backend._extra_env == {"SEAT_BINDING": "codex_cli/m"}


def test_turn_without_seat_env_spawns_exactly_as_before(tmp_path: Path):
    fake = FakeCli(
        tmp_path,
        [[
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}},
            {"type": "result", "usage": {}},
        ]],
    )
    backend = mlb.CliManagerBackend(
        "claude_cli", "m", tmp_path, plan_builder=fake.plan_builder, spawn=fake.spawn
    )
    fake.open_gate()

    assert backend._extra_env is None
    assert [event["type"] for event in backend.send("hi")] == ["assistant_text", "turn_end"]
    # NF-2026-03172: a claude turn's prompt is one stream-json user line on stdin.
    assert fake.argv_calls and len(fake.stdin_texts) == 1
    line = json.loads(fake.stdin_texts[0])
    assert line["type"] == "user" and line["message"]["content"][0]["text"] == "hi"


def test_empty_seat_env_inherits_instead_of_spawning_blank(tmp_path: Path):
    # Regression: provision returns {} for claude (no bindings needed); a bare
    # env kills the child in milliseconds with no provider signal, recorded as
    # worker_process_failure_no_provider_refusal_signal.
    backend = mlb.CliManagerBackend("claude_cli", "m", tmp_path, extra_env={})
    assert backend._extra_env is None

    build = mlb.manager_backend_factory(
        tmp_path,
        declares_route=lambda *_a: True,
        seat_env_provider=lambda _b, _m: {},
    )
    assert build("claude_cli", "m")._extra_env is None


def test_seat_env_merges_over_inherited_environment(tmp_path: Path, monkeypatch: Any) -> None:
    # Regression: a wholesale env replace drops SystemRoot/PATH and Bun dies
    # in ~0.1s with no provider signal (worker_process_failure). Seat bindings
    # must merge over inheritance.
    monkeypatch.setenv("SEAT_INHERIT_PROBE", "kept")
    process = mlb._spawn_cli(
        [sys.executable, "-c", "import os,sys;sys.exit(0 if os.environ.get('SEAT_X') == '1' and os.environ.get('SEAT_INHERIT_PROBE') == 'kept' else 3)"],
        str(tmp_path),
        None,
        {"SEAT_X": "1"},
    )
    try:
        assert process.wait(timeout=30) == 0
    finally:
        for stream in (process.stdout, process.stderr):
            try:
                stream.close()
            except OSError:
                pass


_PWD_PROBE = (
    "import os,sys;sys.exit(0 if os.environ.get('PWD') == sys.argv[1]"
    " and os.environ.get('SEAT_INHERIT_PROBE') == 'kept'"
    " and (len(sys.argv) < 3 or os.environ.get('SEAT_X') == sys.argv[2]) else 3)"
)


def _wait_and_close(process: Any) -> int:
    try:
        return process.wait(timeout=30)
    finally:
        for stream in (process.stdout, process.stderr):
            try:
                stream.close()
            except OSError:
                pass


def test_spawn_cli_binds_pwd_to_cwd_without_seat_env(tmp_path: Path, monkeypatch: Any) -> None:
    # NF-2026-01236: Popen(cwd=) leaves the parent's PWD; OpenCode (Bun) reads
    # its project directory from PWD and would work in the parent's directory.
    monkeypatch.setenv("PWD", "stale-parent-directory")
    monkeypatch.setenv("SEAT_INHERIT_PROBE", "kept")
    process = mlb._spawn_cli([sys.executable, "-c", _PWD_PROBE, str(tmp_path)], str(tmp_path))
    assert _wait_and_close(process) == 0


def test_spawn_cli_pwd_overrides_seat_supplied_pwd(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("PWD", "stale-parent-directory")
    monkeypatch.setenv("SEAT_INHERIT_PROBE", "kept")
    process = mlb._spawn_cli(
        [sys.executable, "-c", _PWD_PROBE, str(tmp_path), "1"],
        str(tmp_path),
        None,
        {"SEAT_X": "1", "PWD": "seat-supplied"},
    )
    assert _wait_and_close(process) == 0


def test_spawn_cli_without_cwd_inherits_pwd_unchanged(monkeypatch: Any) -> None:
    monkeypatch.setenv("PWD", "stale-parent-directory")
    monkeypatch.setenv("SEAT_INHERIT_PROBE", "kept")
    process = mlb._spawn_cli([sys.executable, "-c", _PWD_PROBE, "stale-parent-directory"], None)
    assert _wait_and_close(process) == 0


def test_seat_turn_passes_merged_env_to_spawn(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    def spawn(argv: Any, cwd: Any, stdin_text: Any = None, env: Any = None) -> Any:
        seen.update(env=env)
        raise OSError("stop-here")

    backend = mlb.CliManagerBackend(
        "codex_cli", "m", tmp_path,
        plan_builder=lambda *a, **k: SimplePlan(["codex"], str(tmp_path)),
        spawn=spawn,
        extra_env={"SEAT_BINDING": "x"},
    )
    assert [event["type"] for event in backend.send("hi")] == ["error"]
    # The backend forwards seat bindings untouched; _spawn_cli merges them
    # over the inherited environment (SystemRoot/PATH) at spawn time.
    assert seen["env"] == {"SEAT_BINDING": "x"}


def test_stream_tokens_keep_thinking_on_without_a_level_and_normalize_the_level() -> None:
    assert mlb.manager_stream_tokens("opencode_cli") == ["--thinking"]
    # NF-2026-01417: apply_manager_stream_tokens now appends for opencode_cli too.
    assert mlb.apply_manager_stream_tokens("opencode_cli", ["opencode", "run", "hi"]) == [
        "opencode", "run", "hi", "--thinking",
    ]
    assert mlb.apply_manager_stream_tokens("opencode_cli", ["opencode", "run", "--model", "m"], "high") == [
        "opencode", "run", "--model", "m", "--thinking",
    ]
    assert mlb.apply_manager_stream_tokens("claude_cli", ["claude", "-p"], " High ") == [
        "claude", "-p", "--include-partial-messages", "--thinking-display", "summarized", "--effort", "high",
    ]
    effort = ["-c", 'model_reasoning_effort="high"']
    assert mlb.apply_manager_stream_tokens("codex_cli", ["codex", "--json"], "high") == [
        "codex", "--json", *effort,
    ]
    assert mlb.apply_manager_stream_tokens("codex_cli", [], "high") == effort


def _replay_cli_script(tmp_path: Path) -> Path:
    script = tmp_path / "replay_cli.py"
    script.write_text(
        textwrap.dedent(
            """
            import sys

            mode = sys.argv[1]
            if mode == "reject":
                print("error: unknown option '--thinking-display'", file=sys.stderr, flush=True)
                sys.exit(1)
            if mode == "success":
                print('{"type": "system", "subtype": "init", "session_id": "conv-ok", "model": "claude-opus-5"}', flush=True)
                print('{"type": "result", "usage": {}}', flush=True)
                sys.exit(0)
            print("some unrelated provider failure", file=sys.stderr, flush=True)
            sys.exit(1)
            """
        ),
        encoding="utf-8",
    )
    return script


def test_a_claude_turn_retries_once_when_the_cli_rejects_thinking_display(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(mlb, "_THINKING_DISPLAY_REJECTIONS", {})
    monkeypatch.setattr(
        mlb.cli_model_discovery,
        "record_claude_resolution",
        lambda repo, alias, resolved: None,
    )
    script = _replay_cli_script(tmp_path)
    calls: list[list[str]] = []

    def spawn(argv: Any, cwd: Any, stdin_text: Any = None) -> Any:
        calls.append(list(argv))
        mode = "reject" if len(calls) == 1 else "success"
        return subprocess.Popen(
            [sys.executable, str(script), mode],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )

    cli = mlb.CliManagerBackend(
        "claude_cli",
        "opus",
        tmp_path,
        plan_builder=lambda backend_id, prompt, repo, *, model="": SimplePlan(
            _ADAPTER_SHAPES[backend_id](prompt, model), str(repo)
        ),
        spawn=spawn,
    )
    cli.start("brief")
    events = list(cli.send("go"))

    assert len(calls) == 2
    assert "--thinking-display" in calls[0]
    assert "--thinking-display" not in calls[1]
    assert "--include-partial-messages" in calls[1]
    assert events and all(event["type"] != "error" for event in events)
    # NF-2026-01977: the rejection is scoped to the binary that refused the flag.
    identity = mlb.cli_identity(calls[0][0])
    assert "--thinking-display" not in mlb.manager_stream_tokens("claude_cli", identity=identity)
    assert "--include-partial-messages" in mlb.manager_stream_tokens("claude_cli", identity=identity)
    assert "--thinking-display" in mlb.manager_stream_tokens("claude_cli")
    assert events[-1]["payload"]["thinking_display"]["state"] == "rejected"
    cli.close()


def test_a_claude_turn_with_unrelated_nonzero_exit_keeps_the_error_path(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(mlb, "_THINKING_DISPLAY_REJECTIONS", {})
    monkeypatch.setattr(
        mlb.cli_model_discovery,
        "record_claude_resolution",
        lambda repo, alias, resolved: None,
    )
    script = _replay_cli_script(tmp_path)
    calls: list[list[str]] = []

    def spawn(argv: Any, cwd: Any, stdin_text: Any = None) -> Any:
        calls.append(list(argv))
        return subprocess.Popen(
            [sys.executable, str(script), "other"],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )

    cli = mlb.CliManagerBackend(
        "claude_cli",
        "opus",
        tmp_path,
        plan_builder=lambda backend_id, prompt, repo, *, model="": SimplePlan(
            _ADAPTER_SHAPES[backend_id](prompt, model), str(repo)
        ),
        spawn=spawn,
    )
    cli.start("brief")
    events = list(cli.send("go"))
    cli.close()

    assert len(calls) == 1
    errors = [event for event in events if event["type"] == "error"]
    assert len(errors) == 1
    assert "--thinking-display" in mlb.manager_stream_tokens("claude_cli", identity=mlb.cli_identity(calls[0][0]))
