"""The host-side manager launch plan (NF-2026-00963).

A worker CLI stays confined on Windows; the owner's manager seat is planned
by :func:`aiworkhub.runtime_adapters.build_manager_command` and is not.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

from aiworkhub import manager_loop_backends, runtime_adapters


def test_worker_command_still_refuses_a_native_cli_on_windows(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(runtime_adapters, "_is_windows_host", lambda: True)
    plan = runtime_adapters.build_runtime_command(
        "claude_cli",
        "p",
        tmp_path,
        executable_overrides={"claude_cli": sys.executable},
    )
    assert plan.launchable is False
    assert (
        plan.validation_reason
        == "windows_native_cli_requires_appcontainer_sandbox"
    )


def test_manager_command_is_launchable_on_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_adapters, "_is_windows_host", lambda: True)
    plan = runtime_adapters.build_manager_command(
        "claude_cli",
        "p",
        tmp_path,
        executable_overrides={"claude_cli": sys.executable},
    )
    assert plan.launchable is True
    assert plan.argv


def test_manager_argv_differs_from_the_worker_only_in_its_tool_lists(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(runtime_adapters, "_is_windows_host", lambda: False)
    # The same model on both sides: a manager plan that dropped it would differ.
    worker_plan = runtime_adapters.build_runtime_command(
        "claude_cli",
        "p",
        tmp_path,
        model="claude-opus-5",
        executable_overrides={"claude_cli": sys.executable},
    )
    manager_plan = runtime_adapters.build_manager_command(
        "claude_cli",
        "p",
        tmp_path,
        model="claude-opus-5",
        executable_overrides={"claude_cli": sys.executable},
    )
    # The legacy canonical id reaches Claude Code as the id the hub pins for
    # its family: a CLI alias is not guaranteed to be the newest model.
    assert manager_plan.argv[manager_plan.argv.index("--model") + 1] == "claude-opus-5-5"
    assert "mcp__AIWorkHub" in manager_plan.argv
    assert not any(
        token.startswith("mcp__aiworkhub_worker_ai_tools__")
        for token in manager_plan.argv
    )
    assert "Grep" in manager_plan.argv
    assert "Edit" in manager_plan.argv
    assert "--permission-mode" in manager_plan.argv
    assert "dontAsk" in manager_plan.argv
    assert any(
        token.startswith("mcp__aiworkhub_worker_ai_tools__")
        for token in worker_plan.argv
    )
    assert "mcp__AIWorkHub" not in worker_plan.argv
    manager_tools = manager_plan.argv.index("--allowedTools")
    worker_tools = worker_plan.argv.index("--allowedTools")
    worker_prefix = worker_plan.argv[:worker_tools]
    manager_prefix = manager_plan.argv[:manager_tools]
    assert "--tools" in worker_prefix
    assert "--disable-slash-commands" in worker_prefix
    # --tools carries one comma-joined value that is a tool list, not launch
    # shape: the manager and the worker differ only in that value.
    assert manager_prefix.count("--tools") == 1
    assert manager_prefix.count("--disable-slash-commands") == 1
    tools_at = manager_prefix.index("--tools")
    assert tools_at == worker_prefix.index("--tools")
    assert manager_prefix[tools_at + 1] == "Bash,Read,Write,ToolSearch"
    assert manager_prefix[tools_at + 1] == ",".join(
        runtime_adapters.CLAUDE_MANAGER_TOOLS
    )
    assert (
        manager_prefix[: tools_at + 1] + manager_prefix[tools_at + 2 :]
        == worker_prefix[: tools_at + 1] + worker_prefix[tools_at + 2 :]
    )
    # Write is allowed (new files only, per the tool guard); Edit stays denied.
    disallowed_at = manager_plan.argv.index("--disallowedTools")
    assert "Write" in manager_plan.argv[manager_tools + 1 : disallowed_at]
    assert "Write" not in manager_plan.argv[disallowed_at + 1 :]
    assert "Edit" in manager_plan.argv[disallowed_at + 1 :]
    assert "Write" in runtime_adapters.CLAUDE_MANAGER_ALLOWED_TOOLS
    assert "Edit" in runtime_adapters.CLAUDE_MANAGER_DISALLOWED_TOOLS
    # The prompt travels on stdin, so no argument follows a variadic option.
    assert "p" not in manager_plan.argv
    assert worker_plan.stdin_text == "p"
    assert manager_plan.stdin_text == "p"


def test_manager_command_refuses_an_unknown_adapter(tmp_path):
    plan = runtime_adapters.build_manager_command("no_such_adapter", "p", tmp_path)
    assert plan.launchable is False


def test_cli_manager_backend_defaults_to_the_manager_command(tmp_path):
    backend = manager_loop_backends.CliManagerBackend("claude_cli", "m", tmp_path)
    assert backend._plan_builder is runtime_adapters.build_manager_command


def _referencing_modules(package_dir: Path) -> set[str]:
    """The modules in ``package_dir`` whose code names ``build_manager_command``.

    NF-2026-03371: an identifier is spelled out in the text, so a module without that
    text is never parsed; a module that has it is judged by its identifiers as before.
    """
    found: set[str] = set()
    for path in sorted(package_dir.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "build_manager_command" not in text:
            continue
        tree = ast.parse(text)
        identifiers = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                identifiers.add(node.id)
            elif isinstance(node, ast.Attribute):
                identifiers.add(node.attr)
        if "build_manager_command" in identifiers:
            found.add(path.name)
    return found


def test_build_manager_command_is_referenced_only_by_its_two_modules():
    allowed = {"runtime_adapters.py", "manager_loop_backends.py"}
    package_dir = Path(runtime_adapters.__file__).parent
    for name in sorted(_referencing_modules(package_dir)):
        assert name in allowed


def test_planted_manager_command_reference_is_found(tmp_path):
    (tmp_path / "stray.py").write_text(
        "from x import build_manager_command\nbuild_manager_command('a')\n", encoding="utf-8"
    )
    (tmp_path / "plain.py").write_text("VALUE = 1\n", encoding="utf-8")
    assert _referencing_modules(tmp_path) == {"stray.py"}
