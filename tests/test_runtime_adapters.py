"""Focused tests for pure runtime adapter command planning."""

from __future__ import annotations

import os
import sys
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import runtime_adapters, worker_workspace  # noqa: E402


@pytest.fixture(autouse=True)
def _exercise_portable_adapter_planning(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep command-shape tests independent of the executing host OS."""

    monkeypatch.setattr(runtime_adapters, "_is_windows_host", lambda: False)


def _executable(tmp_path: Path, name: str) -> Path:
    executable = tmp_path / name
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(0o755)
    return executable.resolve()


def test_claude_argv_is_current_noninteractive_shape(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    executable = _executable(tmp_path, "claude")
    calls = []

    def fake_which(binary):
        calls.append(binary)
        return str(executable)

    monkeypatch.setattr(runtime_adapters.shutil, "which", fake_which)
    plan = runtime_adapters.build_runtime_command(
        "claude_cli",
        "Implement the focused change",
        repo,
        model="claude-sonnet-current",
    )

    assert calls == ["claude"]
    assert plan.argv == [
        str(executable),
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        "dontAsk",
        "--tools",
        ",".join(runtime_adapters.claude_builtin_tools(read_only=False)),
        "--disable-slash-commands",
        "--allowedTools",
        *runtime_adapters.claude_allowed_tools(read_only=False),
        # NF-2026-02519: a write worker persists its session for rework resume.
        "--disallowedTools",
        *runtime_adapters.claude_disallowed_tools(read_only=False),
        "--model",
        "claude-sonnet-current",
    ]
    assert plan.stdin_text == "Implement the focused change"


@pytest.mark.parametrize("model", ["claude-haiku-4.5", "haiku"])
def test_claude_cli_argv_uses_the_pinned_haiku_id(monkeypatch, tmp_path, model):
    """A Claude Code alias is not guaranteed to be the newest model, so the hub pins."""
    repo = tmp_path / "repo"
    repo.mkdir()
    executable = _executable(tmp_path, "claude")
    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda binary: str(executable))

    plan = runtime_adapters.build_runtime_command(
        "claude_cli",
        "Prompt",
        repo,
        model=model,
    )

    model_index = plan.argv.index("--model")
    assert plan.argv[model_index + 1] == "claude-haiku-5-5"


@pytest.mark.parametrize(
    ("model", "pinned"),
    [("claude-opus-5", "claude-opus-5-5"), ("claude-sonnet-5", "claude-sonnet-5-5")],
)
def test_claude_cli_argv_uses_the_pinned_opus_and_sonnet_ids(monkeypatch, tmp_path, model, pinned):
    repo = tmp_path / "repo"
    repo.mkdir()
    executable = _executable(tmp_path, "claude")
    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda binary: str(executable))

    plan = runtime_adapters.build_runtime_command(
        "claude_cli",
        "Prompt",
        repo,
        model=model,
    )

    model_index = plan.argv.index("--model")
    assert plan.argv[model_index + 1] == pinned


def _claude_tool_lists(argv: list[str]) -> tuple[list[str], list[str]]:
    # NF-2026-02519: read-only plans end the allowed list with
    # --no-session-persistence; write workers persist and go straight on.
    end = (
        "--no-session-persistence"
        if "--no-session-persistence" in argv
        else "--disallowedTools"
    )
    allowed = argv[argv.index("--allowedTools") + 1: argv.index(end)]
    rest = argv[argv.index("--disallowedTools") + 1:]
    denied = rest[: rest.index("--model")] if "--model" in rest else rest
    return allowed, denied


@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize("windows_powershell", [False, True])
def test_claude_worker_tools_flag_is_the_role_builtin_set(
    monkeypatch, tmp_path, read_only, windows_powershell
):
    """``--tools`` is availability: the role's built-in names plus ``ToolSearch``.

    Covers build and read-only roles under Bash and PowerShell. No MCP name,
    no Claude-wide tool (WebSearch, Workflow, Task, CronCreate ...) may appear.
    """
    shell = (
        runtime_adapters.CLAUDE_SHELL_POWERSHELL
        if windows_powershell
        else runtime_adapters.CLAUDE_SHELL_BASH
    )
    monkeypatch.setattr(runtime_adapters, "_is_windows_host", lambda: windows_powershell)
    executable = _executable(tmp_path, "claude")
    extra = (
        {"outer_sandbox_backend": runtime_adapters.WINDOWS_APPCONTAINER_SANDBOX_BACKEND}
        if windows_powershell
        else {}
    )
    plan = runtime_adapters.build_runtime_command(
        "claude_cli",
        "Prompt",
        tmp_path,
        read_only=read_only,
        executable_overrides={"claude_cli": str(executable)},
        **extra,
    )

    assert plan.argv, plan.validation_reason
    names = plan.argv[plan.argv.index("--tools") + 1].split(",")
    expected = (
        [name for name in ["Read", shell, "Grep", "Glob"] if name != "PowerShell"]
        if read_only
        else [name for name in ["Read", shell, "Write"] if name != "PowerShell"]
    ) + ["ToolSearch"]
    # NF-2026-01144: the AppContainer worker gets no shell name in --tools.
    if windows_powershell:
        assert "PowerShell" not in names and "Bash" not in names
    assert names == expected
    assert "--disable-slash-commands" in plan.argv
    assert not any(name.startswith("mcp__") for name in names)
    for banned in (
        "WebSearch", "WebFetch", "Workflow", "Task", "CronCreate", "Skill", "SendMessage",
        "ScheduleWakeup", "TaskStop", "EnterWorktree",
    ):
        assert banned not in names


@pytest.mark.parametrize("read_only", [False, True])
def test_claude_windows_appcontainer_worker_gets_powershell_lists(
    monkeypatch, tmp_path, read_only
):
    """NF-2026-01043: Git Bash cannot start inside the AppContainer."""
    monkeypatch.setattr(runtime_adapters, "_is_windows_host", lambda: True)
    executable = _executable(tmp_path, "claude")
    plan = runtime_adapters.build_runtime_command(
        "claude_cli",
        "Prompt",
        tmp_path,
        read_only=read_only,
        executable_overrides={"claude_cli": str(executable)},
        outer_sandbox_backend=runtime_adapters.WINDOWS_APPCONTAINER_SANDBOX_BACKEND,
    )

    assert plan.argv, plan.validation_reason
    allowed, denied = _claude_tool_lists(plan.argv)
    shell = runtime_adapters.CLAUDE_SHELL_POWERSHELL
    # NF-2026-01144: AppContainer PowerShell starts at C:\ -- no shell at all.
    assert allowed == [
        name
        for name in runtime_adapters.claude_allowed_tools(read_only=read_only, shell=shell)
        if name != "PowerShell"
    ]
    assert "PowerShell" not in allowed and "Bash" not in allowed
    assert "PowerShell" in denied
    assert "Bash" in denied
    for name in runtime_adapters.claude_disallowed_tools(read_only=read_only, shell=shell):
        assert name in denied
    tools = plan.argv[plan.argv.index("--tools") + 1].split(",")
    assert "PowerShell" not in tools and "Bash" not in tools


def test_claude_non_windows_worker_argv_is_unchanged(tmp_path):
    executable = _executable(tmp_path, "claude")
    plan = runtime_adapters.build_runtime_command(
        "claude_cli",
        "Prompt",
        tmp_path,
        executable_overrides={"claude_cli": str(executable)},
    )

    allowed, denied = _claude_tool_lists(plan.argv)
    assert allowed == list(runtime_adapters.claude_allowed_tools(read_only=False))
    assert denied == list(runtime_adapters.claude_disallowed_tools(read_only=False))
    assert not any(tool.startswith("PowerShell") for tool in allowed + denied)


def test_claude_windows_manager_host_argv_is_unchanged(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime_adapters, "_is_windows_host", lambda: True)
    executable = _executable(tmp_path, "claude")
    plan = runtime_adapters.build_manager_command(
        "claude_cli",
        "Prompt",
        tmp_path,
        executable_overrides={"claude_cli": str(executable)},
    )

    assert plan.argv, plan.validation_reason
    allowed, denied = _claude_tool_lists(plan.argv)
    assert allowed == list(runtime_adapters.CLAUDE_MANAGER_ALLOWED_TOOLS)
    assert denied == list(runtime_adapters.CLAUDE_MANAGER_DISALLOWED_TOOLS)


def test_claude_partial_stream_is_opt_in_for_explicit_live_budget(
    monkeypatch, tmp_path
):
    repo = tmp_path / "repo"
    repo.mkdir()
    executable = _executable(tmp_path, "claude")
    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda _: str(executable))

    compact = runtime_adapters.build_runtime_command("claude_cli", "Prompt", repo)
    live_budget = runtime_adapters.build_runtime_command(
        "claude_cli", "Prompt", repo, include_partial_messages=True
    )

    assert "--include-partial-messages" not in compact.argv
    assert "--include-partial-messages" in live_budget.argv
    assert "--cwd" not in compact.argv
    assert compact.cwd == str(repo.resolve())
    assert compact.executable == str(executable)
    assert compact.launchable is True
    assert compact.manual_only is False
    assert compact.validation_ok is True
    assert compact.validation_reason == ""

    with pytest.raises(FrozenInstanceError):
        compact.cwd = "/different"  # type: ignore[misc]


def test_claude_omits_model_when_not_requested(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    executable = _executable(tmp_path, "claude")
    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda _: str(executable))

    plan = runtime_adapters.build_runtime_command("claude_cli", "Prompt", repo)

    assert plan.argv == [
        str(executable),
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        "dontAsk",
        "--tools",
        ",".join(runtime_adapters.claude_builtin_tools(read_only=False)),
        "--disable-slash-commands",
        "--allowedTools",
        *runtime_adapters.claude_allowed_tools(read_only=False),
        # NF-2026-02519: a write worker persists its session for rework resume.
        "--disallowedTools",
        *runtime_adapters.claude_disallowed_tools(read_only=False),
    ]
    assert plan.stdin_text == "Prompt"


def test_a_read_only_role_gets_a_read_only_argv(monkeypatch, tmp_path):
    """The same builder, the other role.

    The literal these tests used to pin was one flat list for every worker, so
    a card marked read_only still received Write, Edit, semantic_edit_apply and
    three write-intent tools. Pinning the role's own set keeps that from being
    re-frozen by the next person who updates the literal.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    executable = _executable(tmp_path, "claude")
    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda _: str(executable))

    plan = runtime_adapters.build_runtime_command(
        "claude_cli", "Prompt", repo, read_only=True
    )

    allowed = plan.argv[plan.argv.index("--allowedTools") + 1:]
    allowed = allowed[: allowed.index("--no-session-persistence")]
    assert tuple(allowed) == runtime_adapters.claude_allowed_tools(read_only=True)
    assert "Write" not in allowed
    assert "Edit" not in allowed
    assert not any("write_intent" in tool for tool in allowed)
    assert not any("semantic_edit" in tool for tool in allowed)


def test_claude_raw_discovery_is_provider_denied(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    executable = _executable(tmp_path, "claude")
    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda _: str(executable))

    plan = runtime_adapters.build_runtime_command("claude_cli", "Prompt", repo)

    start = plan.argv.index("--disallowedTools") + 1
    denied = tuple(plan.argv[start:])
    assert denied == runtime_adapters.claude_disallowed_tools(read_only=False)
    # Raw discovery stays denied in full, and the raw validation spellings the
    # bounded MCP runner replaces are denied alongside it (token audit
    # 2026-09-08: validation was 42.7% of every worker tool-result byte).
    assert set(runtime_adapters.CLAUDE_RAW_DISCOVERY_DENIES) <= set(denied)
    assert set(runtime_adapters.CLAUDE_WORKER_VALIDATION_SHELL_DENIES) <= set(denied)


def test_claude_reviewer_argv_grants_native_search_and_denies_host_report_tools(
    monkeypatch, tmp_path,
):
    """The reviewer role's own deny list actually reaches the process.

    The read-only reviewer keeps the shell denies, receives ``Grep``/``Glob``
    instead (its sandbox is Landlock read-only with an empty
    ``allowed_writes``), and is additionally denied the host tools that would
    file its report where the supervisor never reads.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    executable = _executable(tmp_path, "claude")
    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda _: str(executable))

    plan = runtime_adapters.build_runtime_command(
        "claude_cli", "Prompt", repo, read_only=True
    )

    allowed = plan.argv[plan.argv.index("--allowedTools") + 1:]
    allowed = allowed[: allowed.index("--no-session-persistence")]
    denied = plan.argv[plan.argv.index("--disallowedTools") + 1:]
    assert {"Grep", "Glob"} <= set(allowed)
    assert tuple(denied) == runtime_adapters.claude_disallowed_tools(read_only=True)
    assert "Grep" not in denied and "Glob" not in denied
    assert "Bash(grep *)" in denied
    assert {"ReportFindings", "ScheduleWakeup"} <= set(denied)


def test_claude_worker_uses_bounded_noninteractive_permissions(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    executable = _executable(tmp_path, "claude")
    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda _: str(executable))

    plan = runtime_adapters.build_runtime_command("claude_cli", "Prompt", repo)

    assert plan.argv[plan.argv.index("--permission-mode") + 1] == "dontAsk"
    assert "--allowedTools" in plan.argv
    assert "mcp__aiworkhub_worker_ai_tools__aiworkhub_worker_source_graph_query" in plan.argv
    assert "--dangerously-skip-permissions" not in plan.argv
    assert "--allow-dangerously-skip-permissions" not in plan.argv


def test_claude_has_no_automatic_monetary_budget_cap(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    executable = _executable(tmp_path, "claude")
    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda _: str(executable))

    plan = runtime_adapters.build_runtime_command("claude_cli", "Prompt", repo)
    assert "--max-budget-usd" not in plan.argv


def test_codex_argv_preserves_spaces_and_unicode(monkeypatch, tmp_path):
    repo = tmp_path / "repo with spaces თბილისი"
    repo.mkdir()
    executable = _executable(tmp_path, "codex")
    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda _: str(executable))
    prompt = "შეასწორე café 東京; keep $TOKEN literal"

    plan = runtime_adapters.build_runtime_command(
        "codex_cli",
        prompt,
        repo,
        model="gpt model Ω",
    )

    assert plan.argv == [
        str(executable),
        "exec",
        "--json",
        "--ephemeral",
        "-s",
        "workspace-write",
        "-C",
        str(repo.resolve()),
        "--model",
        "gpt model Ω",
        "-",
    ]
    assert plan.argv[-1] == "-"
    assert plan.stdin_text == prompt
    assert plan.cwd == str(repo.resolve())
    assert plan.launchable is True


def test_codex_inner_sandbox_can_be_disabled_only_by_explicit_outer_sandbox_env(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    executable = _executable(tmp_path, "codex")
    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda _: str(executable))
    monkeypatch.setenv(
        runtime_adapters.CODEX_INNER_SANDBOX_MODE_ENV,
        "danger-full-access",
    )

    plan = runtime_adapters.build_runtime_command("codex_cli", "prompt", repo)

    assert plan.launchable is True
    assert plan.argv[plan.argv.index("-s") + 1] == "danger-full-access"


def test_invalid_adapter_is_rejected_without_discovery(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def unexpected_which(_):
        raise AssertionError("unsupported adapters must not trigger discovery")

    monkeypatch.setattr(runtime_adapters.shutil, "which", unexpected_which)
    plan = runtime_adapters.build_runtime_command("shell_cli", "Prompt", repo)

    assert plan.adapter_id == "shell_cli"
    assert plan.argv == []
    assert plan.executable is None
    assert plan.launchable is False
    assert plan.manual_only is False
    assert plan.validation_ok is False
    assert plan.validation_reason == "unsupported adapter"


def test_missing_repo_is_rejected_before_discovery(monkeypatch, tmp_path):
    def unexpected_which(_):
        raise AssertionError("an invalid cwd must stop executable discovery")

    monkeypatch.setattr(runtime_adapters.shutil, "which", unexpected_which)
    plan = runtime_adapters.build_runtime_command(
        "claude_cli", "Prompt", tmp_path / "missing"
    )

    assert plan.argv == []
    assert plan.cwd is None
    assert plan.launchable is False
    assert plan.validation_ok is False
    assert "repo path" in plan.validation_reason


@pytest.mark.parametrize("prompt", ["", "  \t\n"])
def test_prompt_must_be_nonempty(prompt, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    plan = runtime_adapters.build_runtime_command("codex_cli", prompt, repo)

    assert plan.argv == []
    assert plan.validation_ok is False
    assert plan.validation_reason == "prompt must be a nonempty string"


def test_deepseek_is_clear_manual_only_status(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def unexpected_which(_):
        raise AssertionError("manual-only adapters have no executable")

    monkeypatch.setattr(runtime_adapters.shutil, "which", unexpected_which)
    plan = runtime_adapters.build_runtime_command(
        "deepseek_manual", "Review this task manually", repo
    )

    assert plan.adapter_id == "deepseek_manual"
    assert plan.argv == []
    assert plan.cwd == str(repo.resolve())
    assert plan.executable is None
    assert plan.launchable is False
    assert plan.manual_only is True
    assert plan.validation_ok is True
    assert "manual-only" in plan.validation_reason
    assert plan.as_dict() == {
        "adapter_id": "deepseek_manual",
        "argv": [],
        "cwd": str(repo.resolve()),
        "executable": None,
        "launchable": False,
        "manual_only": True,
        "validation_ok": True,
        "validation_reason": "manual-only adapter; no local command is available",
    }


def test_absolute_executable_override_bypasses_which(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    override = _executable(tmp_path, "custom claude")

    def unexpected_which(_):
        raise AssertionError("an explicit override must take precedence")

    monkeypatch.setattr(runtime_adapters.shutil, "which", unexpected_which)
    plan = runtime_adapters.build_runtime_command(
        "claude_cli",
        "Prompt",
        repo,
        executable_overrides={"claude_cli": override},
    )

    assert plan.executable == str(override)
    assert plan.argv[0] == str(override)
    assert plan.launchable is True


@pytest.mark.parametrize("kind", ["relative", "missing", "directory", "not_executable"])
def test_unsafe_executable_overrides_are_rejected(kind, tmp_path):
    if kind == "not_executable" and os.name == "nt":
        pytest.skip("Windows has no POSIX executable mode bit")
    repo = tmp_path / "repo"
    repo.mkdir()

    if kind == "relative":
        override = Path("relative/claude")
    elif kind == "missing":
        override = tmp_path / "missing-claude"
    elif kind == "directory":
        override = tmp_path / "bin-dir"
        override.mkdir()
    else:
        override = tmp_path / "claude-no-exec"
        override.write_text("not executable", encoding="utf-8")
        override.chmod(0o644)

    plan = runtime_adapters.build_runtime_command(
        "claude_cli",
        "Prompt",
        repo,
        executable_overrides={"claude_cli": override},
    )

    assert plan.argv == []
    assert plan.executable is None
    assert plan.launchable is False
    assert plan.validation_ok is False
    assert "override" in plan.validation_reason


def test_unsupported_override_key_is_rejected(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    executable = _executable(tmp_path, "claude")

    plan = runtime_adapters.build_runtime_command(
        "claude_cli",
        "Prompt",
        repo,
        executable_overrides={"unknown_cli": executable},
    )

    assert plan.argv == []
    assert plan.validation_ok is False
    assert plan.validation_reason == "executable overrides contain an unsupported adapter key"


def test_missing_discovered_executable_is_not_launchable(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda _: None)

    plan = runtime_adapters.build_runtime_command("codex_cli", "Prompt", repo)

    assert plan.argv == []
    assert plan.executable is None
    assert plan.launchable is False
    assert plan.validation_ok is False
    assert plan.validation_reason == "executable not found: codex"


def test_module_has_no_process_execution_dependency():
    assert "subprocess" not in runtime_adapters.__dict__


def test_grok_kilo_runtime_plan_is_exact_and_preserves_prompt(tmp_path):
    repo = tmp_path / "repo with spaces"
    repo.mkdir()
    executable = _executable(tmp_path, "kilo")
    prompt = "Inspect one bounded target; keep $TOKEN literal თბილისი"

    plan = runtime_adapters.build_runtime_command(
        "grok_kilo_cli",
        prompt,
        repo,
        executable_overrides={"grok_kilo_cli": executable},
    )

    assert plan.launchable is True
    # NF-2026-01417: the prompt rides stdin_text now, never a positional argv element.
    assert plan.argv == [
        str(executable),
        "run",
        "--pure",
        "--model",
        "xai/grok-4.6",
        "--format",
        "json",
        "--dir",
        str(repo.resolve()),
        "--auto",
    ]
    assert plan.stdin_text == prompt
    assert prompt not in plan.argv
    assert not any("AUTH" in token or "XDG_" in token for token in plan.argv)


@pytest.mark.parametrize(
    "model",
    ["", "   ", "grok-4.6", "xai/grok-4", "openai/gpt-5", "xai/grok-4.6\x00"],
)
def test_grok_kilo_rejects_every_noncanonical_model(model, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    executable = _executable(tmp_path, "kilo")

    plan = runtime_adapters.build_runtime_command(
        "grok_kilo_cli",
        "Prompt",
        repo,
        model=model,
        executable_overrides={"grok_kilo_cli": executable},
    )

    assert plan.launchable is False
    assert plan.argv == []
    assert plan.validation_reason.startswith("unsupported_grok_kilo_model:")


def test_grok_kilo_registry_and_provider_family_are_explicit():
    assert "grok_kilo_cli" in runtime_adapters.SUPPORTED_ADAPTERS
    assert "grok_kilo_cli" in runtime_adapters.LOCAL_ADAPTERS
    assert runtime_adapters.ADAPTER_EXECUTABLES["grok_kilo_cli"] == "kilo"
    assert runtime_adapters.provider_for_adapter("grok_kilo_cli") == "xai"

def test_grok_kilo_preserves_windows_appcontainer_gate(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    executable = _executable(tmp_path, "kilo")
    monkeypatch.setattr(runtime_adapters, "_is_windows_host", lambda: True)

    blocked = runtime_adapters.build_runtime_command(
        "grok_kilo_cli",
        "Prompt",
        repo,
        executable_overrides={"grok_kilo_cli": executable},
    )
    allowed = runtime_adapters.build_runtime_command(
        "grok_kilo_cli",
        "Prompt",
        repo,
        executable_overrides={"grok_kilo_cli": executable},
        outer_sandbox_backend=(
            runtime_adapters.WINDOWS_APPCONTAINER_SANDBOX_BACKEND
        ),
    )

    assert blocked.launchable is False
    assert blocked.validation_reason == (
        runtime_adapters.WINDOWS_NATIVE_CLI_REQUIRES_APPCONTAINER
    )
    assert allowed.launchable is True


def test_codex_windows_stable_shim_resolves_newest_native_executable(
    monkeypatch, tmp_path
):
    local_app_data = tmp_path / "Local"
    codex_root = local_app_data / "OpenAI" / "Codex"
    shim = codex_root / "shim" / "codex.cmd"
    shim.parent.mkdir(parents=True)
    shim.write_text(
        """@echo off
rem Stable launcher for Codex CLI.
setlocal
set "CODEX_ROOT=%LOCALAPPDATA%\\OpenAI\\Codex\\bin"
set "CODEX_BIN="
for /f "delims=" %%i in ('dir /b /a:d /o:-d "%CODEX_ROOT%" 2^>nul') do (
  if not defined CODEX_BIN if exist "%CODEX_ROOT%\\%%i\\codex.exe" set "CODEX_BIN=%CODEX_ROOT%\\%%i\\codex.exe"
)
if not defined CODEX_BIN (
  echo [codex shim] codex.exe not found under "%CODEX_ROOT%" 1>&2
  exit /b 9009
)
"%CODEX_BIN%" %*
""",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    older_dir = codex_root / "bin" / "old"
    newer_dir = codex_root / "bin" / "new"
    older_dir.mkdir(parents=True)
    newer_dir.mkdir(parents=True)
    older = _executable(older_dir, "codex.exe")
    newer = _executable(newer_dir, "codex.exe")
    os.utime(older.parent, (100, 100))
    os.utime(newer.parent, (200, 200))
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setattr(runtime_adapters, "_is_windows_host", lambda: True)
    monkeypatch.setattr(
        runtime_adapters.shutil,
        "which",
        lambda binary: str(shim) if binary == "codex" else None,
    )

    resolution = runtime_adapters.resolve_executable("codex_cli")

    assert resolution == runtime_adapters.ExecutableResolution(
        "codex_cli", str(newer), True, ""
    )


@pytest.mark.parametrize("case", ["x64", "arm64", "bundled", "missing", "no-appdata", "unknown-arch"])
def test_codex_windows_npm_forwarder_resolves_native_or_fails_closed(monkeypatch, tmp_path, case):
    local = tmp_path / "Local"
    roaming = tmp_path / "Roaming"
    shim = local / "OpenAI" / "Codex" / "shim" / "codex.cmd"
    shim.parent.mkdir(parents=True)
    shim.write_text(
        '@echo off\nrem Official npm launcher.\ncall "%APPDATA%\\npm\\codex.cmd" %*\nexit /b %ERRORLEVEL%\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    package = roaming / "npm" / "node_modules" / "@openai" / "codex"
    arch, triple = ("arm64", "aarch64-pc-windows-msvc") if case == "arm64" else ("x64", "x86_64-pc-windows-msvc")
    vendor = package / "vendor" if case == "bundled" else package / "node_modules" / "@openai" / f"codex-win32-{arch}" / "vendor"
    bin_dir = vendor / triple / "bin"
    bin_dir.mkdir(parents=True)
    native = _executable(bin_dir, "codex.exe")
    if case == "missing":
        native.unlink()
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("APPDATA", str(roaming) if case != "no-appdata" else "")
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "ARM64" if case == "arm64" else "AMD64")
    if case == "unknown-arch":
        monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "unknown")
    monkeypatch.setattr(runtime_adapters, "_is_windows_host", lambda: True)
    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda _: str(shim))

    resolution = runtime_adapters.resolve_executable("codex_cli")

    if case in {"missing", "no-appdata", "unknown-arch"}:
        assert not resolution.ok
        assert resolution.executable is None
        assert resolution.reason == "Codex stable launcher target not found"
    else:
        assert resolution.ok
        assert resolution.executable == str(native.resolve())


def test_codex_windows_arbitrary_cmd_discovery_is_preserved(monkeypatch, tmp_path):
    shim = _executable(tmp_path, "codex.cmd")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setattr(runtime_adapters, "_is_windows_host", lambda: True)
    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda _: str(shim))

    resolution = runtime_adapters.resolve_executable("codex_cli")

    assert resolution.executable == str(shim)


def test_codex_windows_stable_path_requires_the_expected_shim_shape(
    monkeypatch, tmp_path
):
    local_app_data = tmp_path / "Local"
    shim = local_app_data / "OpenAI" / "Codex" / "shim" / "codex.cmd"
    shim.parent.mkdir(parents=True)
    shim.write_text("@echo off\necho replacement shim\n", encoding="utf-8")
    shim.chmod(0o755)
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setattr(runtime_adapters, "_is_windows_host", lambda: True)
    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda _: str(shim))

    resolution = runtime_adapters.resolve_executable("codex_cli")

    assert resolution.executable == str(shim)


def test_codex_windows_executable_override_is_not_rewritten(monkeypatch, tmp_path):
    override = _executable(tmp_path, "codex.cmd")
    monkeypatch.setattr(runtime_adapters, "_is_windows_host", lambda: True)
    monkeypatch.setattr(
        runtime_adapters.shutil,
        "which",
        lambda _: pytest.fail("an explicit override must bypass PATH discovery"),
    )

    resolution = runtime_adapters.resolve_executable(
        "codex_cli", {"codex_cli": override}
    )

    assert resolution.executable == str(override)


@pytest.mark.parametrize(
    "adapter_id", ["claude_cli", "codex_cli", "grok_kilo_cli"]
)
def test_windows_gate_admits_only_the_backend_the_supervisor_dispatches_on(
    monkeypatch, tmp_path, adapter_id
):
    """A near-miss backend spelling must not buy a launchable Windows plan.

    ``worker_supervisor`` selects its AppContainer launch on the exact string
    ``"windows_appcontainer"``.  Any other spelling accepted here -- the bare
    ``"appcontainer"`` this gate used to take, most of all -- yields a plan
    that reads as sandboxed while the supervisor spawns the worker through
    plain ``subprocess.Popen``, held by a Job Object and nothing else.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    executable = _executable(tmp_path, adapter_id)
    monkeypatch.setattr(runtime_adapters, "_is_windows_host", lambda: True)

    def _plan(backend):
        return runtime_adapters.build_runtime_command(
            adapter_id,
            "Prompt",
            repo,
            executable_overrides={adapter_id: executable},
            outer_sandbox_backend=backend,
        )

    for near_miss in ("appcontainer", "AppContainer", "windows-appcontainer", ""):
        rejected = _plan(near_miss)
        assert rejected.launchable is False, near_miss
        assert rejected.argv == []
        assert rejected.validation_reason == (
            runtime_adapters.WINDOWS_NATIVE_CLI_REQUIRES_APPCONTAINER
        )

    assert _plan(
        runtime_adapters.WINDOWS_APPCONTAINER_SANDBOX_BACKEND
    ).launchable is True


def test_appcontainer_backend_token_is_shared_with_policy_and_supervisor():
    """One identifier, or the planner and the supervisor disagree in silence."""
    assert (
        runtime_adapters.WINDOWS_APPCONTAINER_SANDBOX_BACKEND
        == worker_workspace.WINDOWS_APPCONTAINER_BACKEND
    )
    # The literal worker_supervisor dispatches on.  Read as source text rather
    # than executed, because importing the supervisor here would be a Windows
    # syscall on a Windows runner and a no-op elsewhere -- neither proves the
    # string.
    supervisor_source = (
        Path(runtime_adapters.__file__).with_name("worker_supervisor.py")
    ).read_text(encoding="utf-8")
    assert (
        f'execution_backend == "'
        f'{runtime_adapters.WINDOWS_APPCONTAINER_SANDBOX_BACKEND}"'
    ) in supervisor_source


def test_grok_kilo_discovers_newest_bounded_vscode_extension(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    root = tmp_path / "extensions"
    older_bin = root / "kilocode.kilo-code-7.9.0" / "bin"
    newer_bin = root / "kilocode.kilo-code-7.10.0" / "bin"
    older_bin.mkdir(parents=True)
    newer_bin.mkdir(parents=True)
    # _resolve_kilo_extension_executable globs for platform_io.executable_name
    # ("kilo.exe" on Windows), not the bare "kilo" _executable() defaults to.
    binary_name = runtime_adapters.platform_io.executable_name("kilo")
    older = _executable(older_bin, binary_name)
    newer = _executable(newer_bin, binary_name)
    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda _: None)
    monkeypatch.setattr(
        runtime_adapters, "_default_kilo_extension_roots", lambda: (root,)
    )

    plan = runtime_adapters.build_runtime_command("grok_kilo_cli", "Prompt", repo)

    assert older.exists()
    assert plan.executable == str(newer)
    assert plan.argv[0] == str(newer)


def test_grok_kilo_path_discovery_precedes_extension_fallback(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    path_bin = tmp_path / "path"
    path_bin.mkdir()
    path_kilo = _executable(path_bin, "kilo")

    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda _: str(path_kilo))
    monkeypatch.setattr(
        runtime_adapters,
        "_default_kilo_extension_roots",
        lambda: (_ for _ in ()).throw(AssertionError("fallback must not run")),
    )

    plan = runtime_adapters.build_runtime_command("grok_kilo_cli", "Prompt", repo)
    assert plan.executable == str(path_kilo)


def test_grok_kilo_extension_symlink_is_rejected(monkeypatch, tmp_path, make_symlink):
    repo = tmp_path / "repo"
    repo.mkdir()
    root = tmp_path / "extensions"
    real_bin = tmp_path / "real"
    real_bin.mkdir()
    real = _executable(real_bin, "kilo")
    link = root / "kilocode.kilo-code-9.0.0" / "bin" / "kilo"
    link.parent.mkdir(parents=True)
    make_symlink(real, link)
    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda _: None)
    monkeypatch.setattr(
        runtime_adapters, "_default_kilo_extension_roots", lambda: (root,)
    )

    plan = runtime_adapters.build_runtime_command("grok_kilo_cli", "Prompt", repo)
    assert plan.launchable is False
    assert plan.validation_reason == "executable not found: kilo"


def test_grok_kilo_unstattable_extension_root_is_absent(monkeypatch, tmp_path):
    """A sandbox that denies stat on the extension root (WinError 5 inside an
    AppContainer) reports kilo as not found instead of raising."""
    repo = tmp_path / "repo"
    repo.mkdir()

    class _DeniedRoot(type(tmp_path)):
        def is_symlink(self):
            raise PermissionError(5, "Access is denied", str(self))

    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda _: None)
    monkeypatch.setattr(
        runtime_adapters,
        "_default_kilo_extension_roots",
        lambda: (_DeniedRoot(tmp_path / "extensions"),),
    )

    plan = runtime_adapters.build_runtime_command("grok_kilo_cli", "Prompt", repo)
    assert plan.launchable is False
    assert plan.validation_reason == "executable not found: kilo"


def test_worker_temp_env_vars_is_the_frozen_temp_key_declaration() -> None:
    """NF430: the single declaration of which env keys carry a worker's TMPDIR.

    ``process_launcher.worker_launch_env`` overlays exactly these keys with the
    request-owned ``.aiworkhub/temp/worker/<request_id>`` authority, so their
    identity is contract.  This module still declares only inert naming data --
    never an environment mapping -- and the three names cover POSIX ``TMPDIR``
    plus the ``TMP``/``TEMP`` names Windows and macOS honour.
    """
    assert runtime_adapters.WORKER_TEMP_ENV_VARS == ("TMPDIR", "TMP", "TEMP")
    assert isinstance(runtime_adapters.WORKER_TEMP_ENV_VARS, tuple)
    assert set(runtime_adapters.WORKER_TEMP_ENV_VARS) == {"TMPDIR", "TMP", "TEMP"}


# ---------------------------------------------------------------------------
# Raw-discovery deny enforcement (audit 2026-09-07 §5.3).
#
# The deny existed only on the claude_cli and Copilot branches; codex_cli and
# grok_kilo_cli built their argv with no deny flag at all.  Their CLIs were
# then checked and neither exposes one, so the honest fix is a recorded
# capability fact rather than a flag that would be silently discarded.
# ---------------------------------------------------------------------------

# The flag tokens that actually carry a deny into a provider process.
_DENY_FLAG_MARKERS = ("--disallowedTools", "--deny-tool", "--excluded-tools")


def _argv_carries_a_deny(argv) -> bool:
    return any(
        token == marker or token.startswith(marker + "=")
        for token in argv
        for marker in _DENY_FLAG_MARKERS
    )


def test_raw_discovery_vocabulary_is_single_sourced_and_matches_repo_policy():
    """One command vocabulary feeds every provider tuple, and it is the policy's.

    ``repo_policy.MANDATORY_RAW_DISCOVERY_DENIES`` used to be declarative data
    with no adapter-level consumer.  It cannot be imported by
    ``runtime_adapters`` (``repo_policy`` already imports that module), so the
    binding is asserted here instead.
    """
    from aiworkhub import repo_policy

    assert runtime_adapters.RAW_DISCOVERY_DENIED_COMMANDS == ("grep", "rg", "find", "tree")
    assert (
        runtime_adapters.RAW_DISCOVERY_DENIED_COMMANDS
        == repo_policy.MANDATORY_RAW_DISCOVERY_DENIES
    )
    # The derivation is behaviour-preserving: these are the exact literals the
    # branches carried before the vocabulary was single-sourced.
    assert runtime_adapters.CLAUDE_RAW_DISCOVERY_DENIES == (
        "Grep",
        "Glob",
        "Bash(grep *)",
        "Bash(rg *)",
        "Bash(find *)",
        "Bash(tree *)",
    )
    assert runtime_adapters.COPILOT_RAW_DISCOVERY_DENIES == (
        "shell(grep:*)",
        "shell(rg:*)",
        "shell(find:*)",
        "shell(tree:*)",
    )
    assert runtime_adapters.COPILOT_RAW_DISCOVERY_EXCLUDES == "grep,glob"


@pytest.mark.parametrize(
    ("adapter_id", "binary"),
    [
        ("claude_cli", "claude"),
        ("deepseek_copilot_cli", "copilot"),
        ("glm_copilot_cli", "copilot"),
    ],
)
def test_enforcing_adapter_argv_actually_carries_the_deny(adapter_id, binary, tmp_path):
    """An adapter claiming enforcement must put a real deny flag in its argv."""
    repo = tmp_path / "repo"
    repo.mkdir()
    executable = _executable(tmp_path, binary)

    plan = runtime_adapters.build_runtime_command(
        adapter_id,
        "Prompt",
        repo,
        executable_overrides={adapter_id: executable},
    )

    assert plan.launchable is True
    assert _argv_carries_a_deny(plan.argv)
    assert runtime_adapters.adapter_enforces_raw_discovery_denies(adapter_id) is True

    fact = runtime_adapters.raw_discovery_enforcement_fact(adapter_id)
    assert fact["enforced"] is True
    assert fact["reason"] != runtime_adapters.RAW_DISCOVERY_ENFORCEMENT_UNVERIFIED
    assert fact["denied_commands"] == ["grep", "rg", "find", "tree"]


@pytest.mark.parametrize(
    ("adapter_id", "binary"),
    [("codex_cli", "codex"), ("grok_kilo_cli", "kilo")],
)
def test_nonenforcing_adapter_records_the_fact_instead_of_faking_a_flag(
    adapter_id, binary, tmp_path
):
    """``codex exec`` and ``kilo run`` expose no tool-deny flag (verified 2026-09-07).

    Passing one anyway would be silently discarded -- ``codex`` accepts unknown
    ``-c`` overrides and exits 0 -- and every downstream reader would then treat
    an unenforced run as enforced.  So the argv stays clean and the inability is
    recorded as a launch-time capability fact routing can act on.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    executable = _executable(tmp_path, binary)

    plan = runtime_adapters.build_runtime_command(
        adapter_id,
        "Prompt",
        repo,
        executable_overrides={adapter_id: executable},
    )

    assert plan.launchable is True
    assert not _argv_carries_a_deny(plan.argv)
    assert runtime_adapters.adapter_enforces_raw_discovery_denies(adapter_id) is False

    fact = runtime_adapters.raw_discovery_enforcement_fact(adapter_id)
    assert fact["adapter_id"] == adapter_id
    assert fact["enforced"] is False
    # The reason is a specific, verified statement -- never the unknown default.
    assert fact["reason"] != runtime_adapters.RAW_DISCOVERY_ENFORCEMENT_UNVERIFIED
    assert "no tool-deny flag" in fact["reason"]


def test_enforcement_fact_matches_the_argv_every_local_adapter_actually_builds(tmp_path):
    """The capability fact cannot drift from what the branches really emit.

    This is the test that keeps the fact honest: it builds each local adapter's
    argv and compares "carries a deny flag" against the declared set, so a
    branch that loses its deny, or a set that claims one it never passes, fails
    here rather than in a live worker run.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    observed = set()

    for adapter_id in runtime_adapters.LOCAL_ADAPTERS:
        executable = _executable(tmp_path, f"exe-{adapter_id}")
        plan = runtime_adapters.build_runtime_command(
            adapter_id,
            "Prompt",
            repo,
            executable_overrides={adapter_id: executable},
        )
        if _argv_carries_a_deny(plan.argv):
            observed.add(adapter_id)

    assert observed == set(runtime_adapters.RAW_DISCOVERY_ENFORCING_ADAPTERS)
    for adapter_id in runtime_adapters.LOCAL_ADAPTERS:
        assert runtime_adapters.adapter_enforces_raw_discovery_denies(adapter_id) == (
            adapter_id in observed
        )


def test_every_local_adapter_has_an_explicit_verified_enforcement_reason():
    """No transport may fall through to the unverified default.

    An unknown adapter must still report "does not enforce", so a transport
    added later can never inherit an enforcement claim nobody checked.
    """
    for adapter_id in runtime_adapters.LOCAL_ADAPTERS:
        fact = runtime_adapters.raw_discovery_enforcement_fact(adapter_id)
        assert fact["reason"] != runtime_adapters.RAW_DISCOVERY_ENFORCEMENT_UNVERIFIED, adapter_id

    unknown = runtime_adapters.raw_discovery_enforcement_fact("some_future_cli")
    assert unknown["enforced"] is False
    assert unknown["reason"] == runtime_adapters.RAW_DISCOVERY_ENFORCEMENT_UNVERIFIED
    assert runtime_adapters.adapter_enforces_raw_discovery_denies("some_future_cli") is False


# ---------------------------------------------------------------------------
# Closed tool surface: a SECOND enforcement mechanism, reported separately.
#
# ``adapter_enforces_raw_discovery_denies`` answers "does the argv carry a deny
# flag", and for the vscode_lm family the answer is False by construction --
# they build no provider argv.  Reading that as "unenforced" inverts the truth:
# AIWorkHub is itself the tool server there, and the raw tools are absent from
# the offered set rather than denied.  So the two facts stay separate.
# ---------------------------------------------------------------------------

def test_the_vscode_lm_family_is_reported_as_dispatch_enforced_not_unenforced():
    """Verified against the shipped extension, not assumed.

    ``vscodeLmToolsForRequest`` builds ``options.tools`` only from the frozen
    ``VSCODE_LM_PRIVATE_TOOLS`` array -- 20 ``aiworkhub_*`` entries plus the two
    bridge-internal edit tools -- and a returned call is re-checked against that
    offered set.  There is no Grep, Glob, Edit or Write anywhere on it.
    """
    for adapter_id in (
        runtime_adapters.VSCODE_LM_ADAPTER,
        runtime_adapters.GLM_VSCODE_LM_ADAPTER,
        runtime_adapters.DEEPSEEK_VSCODE_LM_ADAPTER,
    ):
        fact = runtime_adapters.tool_surface_enforcement_fact(adapter_id)
        assert fact["mechanism"] == runtime_adapters.TOOL_SURFACE_MECHANISM_DISPATCH
        assert fact["closed_tool_surface"] is True
        assert fact["raw_discovery_reachable"] is False
        assert fact["raw_editor_deny"] == runtime_adapters.RAW_EDITOR_ABSENT_FROM_SURFACE
        # The argv predicate keeps its exact, narrower meaning.
        assert runtime_adapters.adapter_enforces_raw_discovery_denies(adapter_id) is False


def test_the_argv_predicate_is_not_widened_by_the_new_one():
    """Routing and launch records read the argv fact and must keep its meaning."""
    for adapter_id in runtime_adapters.RAW_DISCOVERY_ENFORCING_ADAPTERS:
        assert runtime_adapters.adapter_serves_a_closed_tool_surface(adapter_id) is False
        fact = runtime_adapters.tool_surface_enforcement_fact(adapter_id)
        assert fact["mechanism"] == runtime_adapters.TOOL_SURFACE_MECHANISM_ARGV


def test_a_search_deny_is_never_reported_as_an_editor_deny():
    """The Copilot pair denies grep/glob and does NOT deny the editor.

    Verified 2026-09-08 from ``copilot help permissions`` on the installed CLI:
    the ``write`` permission kind "matches tools that create and modify files"
    -- one kind for both -- so modifying an existing file cannot be denied
    without also denying new-file creation, which is one of the mandate's own
    exceptions.  Collapsing the two questions would overclaim.
    """
    for adapter_id in (
        runtime_adapters.DEEPSEEK_COPILOT_ADAPTER,
        runtime_adapters.GLM_COPILOT_ADAPTER,
    ):
        fact = runtime_adapters.tool_surface_enforcement_fact(adapter_id)
        assert fact["raw_discovery_reachable"] is False
        assert fact["raw_editor_deny"] == runtime_adapters.RAW_EDITOR_NOT_DENIED

    claude = runtime_adapters.tool_surface_enforcement_fact("claude_cli")
    assert claude["raw_editor_deny"] == (
        runtime_adapters.RAW_EDITOR_MODIFY_DENIED_CREATE_OPEN
    )


def test_an_unknown_adapter_inherits_no_enforcement_claim():
    fact = runtime_adapters.tool_surface_enforcement_fact("some_future_cli")

    assert fact["mechanism"] == runtime_adapters.TOOL_SURFACE_MECHANISM_NONE
    assert fact["closed_tool_surface"] is False
    assert fact["raw_discovery_reachable"] is True
    assert fact["raw_editor_deny"] == runtime_adapters.RAW_EDITOR_NOT_DENIED
    assert runtime_adapters.adapter_serves_a_closed_tool_surface("some_future_cli") is False


def test_every_supported_adapter_has_an_explicit_editor_deny_state():
    """No transport may fall through to the default without being named.

    All nine, not just the locally launched ones: an adapter whose editor state
    is silence is one nobody decided about.
    """
    for adapter_id in runtime_adapters.SUPPORTED_ADAPTERS:
        assert adapter_id in runtime_adapters._RAW_EDITOR_DENY_STATES, adapter_id


def test_the_build_worker_argv_denies_the_raw_editor(tmp_path):
    """The deny reaches the real command line for the one adapter that can."""
    executable = _executable(tmp_path, "claude")
    repo = tmp_path / "repo"
    repo.mkdir()

    plan = runtime_adapters.build_runtime_command(
        "claude_cli", "Prompt", repo,
        executable_overrides={"claude_cli": str(executable)},
    )

    denied = set(plan.argv[plan.argv.index("--disallowedTools") + 1:])
    assert set(runtime_adapters.CLAUDE_WORKER_RAW_EDITOR_DENIES) <= denied
    assert "Edit" in denied
    # Write is not denied: it is the new-file channel and a declared exception.
    assert "Write" not in denied


_REPO_ROOT = Path(__file__).resolve().parents[1]


def _guarded_tree(
    repo: Path, *, hook: bytes | None, matcher: str | None, command: str | None = None
) -> None:
    """Give ``repo`` the tracked settings (optionally re-matched) and a hook copy."""
    import json

    settings = json.loads((_REPO_ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    if matcher is not None:
        settings["hooks"]["PreToolUse"][0]["matcher"] = matcher
    if command is not None:
        settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = command
    (repo / ".claude" / "hooks").mkdir(parents=True)
    (repo / ".claude" / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    if hook is not None:
        (repo / runtime_adapters.CLAUDE_TOOL_GUARD_HOOK_REL).write_bytes(hook)


@pytest.mark.parametrize(
    "state",
    [
        "routed",
        "stale_hook",
        "missing_hook",
        "matcher_without_search",
        "matcher_superset",
        "command_mentions_marker",
        "no_tree",
    ],
)
def test_the_build_worker_hands_grep_and_glob_to_a_verified_tool_guard(tmp_path, state):
    """NF-2026-02669: Grep/Glob reach the hook only when the tree's guard is real.

    The routed tree carries the byte-identical guard and a PreToolUse row whose
    matcher and command are EXACTLY the installer's managed values, so the hook
    judges them by path.  Any other tree -- including a command that merely
    mentions the script's name -- keeps the path-blind name deny: fail closed.
    """
    from aiworkhub import provider_tool_guards

    executable = _executable(tmp_path, "claude")
    repo = tmp_path / "repo"
    repo.mkdir()
    source = runtime_adapters.CLAUDE_TOOL_GUARD_SOURCE.read_bytes()
    if state == "routed":
        _guarded_tree(repo, hook=source, matcher=None)
    elif state == "stale_hook":
        _guarded_tree(repo, hook=source + b"# stale\n", matcher=None)
    elif state == "missing_hook":
        _guarded_tree(repo, hook=None, matcher=None)
    elif state == "matcher_without_search":
        _guarded_tree(
            repo, hook=source, matcher=provider_tool_guards.CLAUDE_TOOL_GUARD_READ_ONLY_MATCHER
        )
    elif state == "matcher_superset":
        _guarded_tree(
            repo, hook=source, matcher=provider_tool_guards.CLAUDE_TOOL_GUARD_MATCHER + "|Task"
        )
    elif state == "command_mentions_marker":
        _guarded_tree(
            repo,
            hook=source,
            matcher=None,
            command="echo .claude/hooks/aiworkhub_tool_guard.py",
        )

    plan = runtime_adapters.build_runtime_command(
        "claude_cli", "Prompt", repo, model="claude-sonnet-current",
        executable_overrides={"claude_cli": str(executable)},
    )

    tools = plan.argv[plan.argv.index("--tools") + 1].split(",")
    allowed, denied = _claude_tool_lists(plan.argv)
    routed = state == "routed"
    assert runtime_adapters.claude_tool_guard_routes_search(repo) is routed
    for name in ("Grep", "Glob"):
        assert (name in tools) is routed
        assert (name in allowed) is routed
        assert (name in denied) is not routed
    if routed:
        assert tools.index("Grep") < tools.index("ToolSearch")
        assert tools.index("Glob") < tools.index("ToolSearch")
    # The shell raw-discovery denies stay on the argv either way.
    assert set(runtime_adapters.CLAUDE_RAW_DISCOVERY_SHELL_DENIES) <= set(denied)


def test_a_reviewer_launch_is_not_rerouted_by_the_tool_guard(tmp_path):
    """The read-only role's own Grep/Glob grant is unchanged by the hook route."""
    executable = _executable(tmp_path, "claude")
    repo = tmp_path / "repo"
    repo.mkdir()
    _guarded_tree(repo, hook=runtime_adapters.CLAUDE_TOOL_GUARD_SOURCE.read_bytes(), matcher=None)

    plan = runtime_adapters.build_runtime_command(
        "claude_cli", "Prompt", repo, read_only=True, model="claude-sonnet-current",
        executable_overrides={"claude_cli": str(executable)},
    )

    allowed, denied = _claude_tool_lists(plan.argv)
    assert allowed == list(runtime_adapters.claude_allowed_tools(read_only=True))
    assert denied == list(runtime_adapters.claude_disallowed_tools(read_only=True))
