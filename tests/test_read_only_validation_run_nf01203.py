"""NF-2026-01203: a read-only card with declared validation can run it.

A read-only card's worker held no validation tool, so it could not run the
card's own pytest.  The grant is the existing ``validation_run`` lane, nothing
else: no write, semantic edit, delete or shell tool is added, a read-only card
without declared validation and every quality-reviewer seat are unchanged, and
the validation run leaves the read-only candidate with zero changed paths.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import agent_tool_instructions as instr  # noqa: E402
from aiworkhub import runtime_adapters as ra  # noqa: E402
from aiworkhub import worker_ai_tools_mcp as w  # noqa: E402
from aiworkhub import worker_workspace  # noqa: E402
from test_launch_latency_nf02570 import (  # noqa: E402,F401
    _isolated_manager_through_claim,
    world,
)

_VALIDATION = f"{ra._WORKER}validation_run"
_VALIDATION_CARD = {"read_only": True, "validation": ["python -m pytest -q tests/test_x.py"]}
_NO_VALIDATION_CARDS = (
    {"read_only": True},
    {"read_only": True, "validation": []},
    {"read_only": True, "validation": ["", "  "]},
    {"read_only": True, "validation": None},
    {"read_only": True, "validation": 7},
)
# Everything that changes something or runs arbitrary code: none may be added.
_FORBIDDEN_FRAGMENTS = ("semantic_edit", "delete_file", "write_intent")


@pytest.fixture(autouse=True)
def _isolated_memo() -> None:
    w._validation_memo_reset()
    yield
    w._validation_memo_reset()


def test_the_predicate_grants_only_a_read_only_card_with_real_validation() -> None:
    assert ra.read_only_card_declares_validation(_VALIDATION_CARD) is True
    assert ra.read_only_card_declares_validation(
        {"read_only": True, "validation": "python -m pytest -q"}
    )
    for card in _NO_VALIDATION_CARDS:
        assert ra.read_only_card_declares_validation(card) is False, card
    assert ra.read_only_card_declares_validation(None) is False
    # A build card (not read-only) is not this grant: it holds the tool already.
    assert ra.read_only_card_declares_validation(
        {"read_only": False, "validation": ["pytest"]}
    ) is False
    assert ra.read_only_card_declares_validation({"validation": ["pytest"]}) is False


def test_a_read_only_card_with_validation_holds_validation_run() -> None:
    granted = ra.claude_allowed_tools(read_only=True, read_only_validation=True)
    assert _VALIDATION in granted
    assert _VALIDATION not in ra.claude_allowed_tools(read_only=True)
    # The write tuple still carries it for a build worker, defined once.
    assert ra.CLAUDE_VALIDATION_TOOLS == (_VALIDATION,)
    assert set(ra.CLAUDE_VALIDATION_TOOLS) <= set(ra.CLAUDE_WRITE_TOOLS)
    # The build worker's list is unaffected by the read-only flag.
    assert _VALIDATION in ra.claude_allowed_tools(read_only=False)
    assert ra.claude_allowed_tools(read_only=False) == ra.claude_allowed_tools(
        read_only=False, read_only_validation=True
    )


def test_the_grant_adds_exactly_validation_run_and_nothing_that_writes() -> None:
    for shell in (ra.CLAUDE_SHELL_BASH, ra.CLAUDE_SHELL_POWERSHELL):
        base = ra.claude_allowed_tools(read_only=True, shell=shell)
        granted = ra.claude_allowed_tools(
            read_only=True, shell=shell, read_only_validation=True
        )
        assert set(granted) - set(base) == {_VALIDATION}
        assert set(base) <= set(granted)
        assert not (set(granted) & (set(ra.CLAUDE_WRITE_TOOLS) - {_VALIDATION}))
        assert "Write" not in granted and "Edit" not in granted
        assert not any(
            fragment in tool for tool in granted for fragment in _FORBIDDEN_FRAGMENTS
        )
        # The built-in list (--tools) is byte-identical: validation_run is MCP.
        assert ra.claude_builtin_tools(
            read_only=True, shell=shell, read_only_validation=True
        ) == ra.claude_builtin_tools(read_only=True, shell=shell)
    assert "Bash" in ra.claude_allowed_tools(read_only=True, read_only_validation=True)


def test_the_granted_seat_is_denied_the_raw_validation_spellings() -> None:
    plain = set(ra.claude_disallowed_tools(read_only=True))
    granted = set(ra.claude_disallowed_tools(read_only=True, read_only_validation=True))
    assert set(ra.CLAUDE_WORKER_VALIDATION_SHELL_DENIES) <= granted
    assert not (set(ra.CLAUDE_WORKER_VALIDATION_SHELL_DENIES) & plain)
    assert plain <= granted
    assert not (granted & set(ra.claude_allowed_tools(read_only=True, read_only_validation=True)))
    shell = ra.CLAUDE_SHELL_POWERSHELL
    mirrored = set(
        ra.claude_disallowed_tools(read_only=True, shell=shell, read_only_validation=True)
    )
    assert {"PowerShell(pytest *)", "PowerShell(ruff *)", "PowerShell(mypy *)"} <= mirrored


def test_a_reviewer_and_a_card_without_validation_are_unchanged() -> None:
    # The quality reviewer is the bare read-only seat: it never sets the flag.
    assert ra.claude_allowed_tools(read_only=True) == ra.claude_allowed_tools(
        read_only=True, read_only_validation=False
    )
    assert not any(t.endswith("validation_run") for t in ra.claude_allowed_tools(read_only=True))
    assert any(t.endswith("quality_review_submit") for t in ra.claude_allowed_tools(read_only=True))
    reviewer = instr.render_worker_runtime_policy("claude_cli", read_only=True)
    assert instr._READ_ONLY_VALIDATION_RULE in reviewer
    assert "validation_run" not in reviewer
    # A reviewer render that happens to carry a card with validation stays a reviewer
    # unless the card itself says read_only.
    assert instr.render_worker_runtime_policy(
        "claude_cli", read_only=True, card={"validation": ["pytest"]}
    ) == reviewer
    for card in _NO_VALIDATION_CARDS:
        assert instr.render_worker_runtime_policy("claude_cli", card=card) == reviewer, card


def test_the_rendered_instructions_keep_the_normal_validation_rule() -> None:
    default = instr.render_worker_runtime_policy("claude_cli")
    granted = instr.render_worker_runtime_policy("claude_cli", card=_VALIDATION_CARD)
    # Byte-identical to the build seat: same rule, exit-preflight line, schema preload.
    assert granted == default
    assert instr._WORKER_VALIDATION_RULE in granted
    assert instr._READ_ONLY_VALIDATION_RULE not in granted
    assert "you hold no validation tool" not in granted
    assert instr._VALIDATION_TOOL_SCHEMA_SELECT in granted
    assert instr._EXIT_PREFLIGHT_AUTO_ATTACH in granted
    assert instr._WORKER_BLOCKER_RULE in granted
    # The explicit read_only flag does not change a granted card.
    assert instr.render_worker_runtime_policy(
        "claude_cli", read_only=True, card=_VALIDATION_CARD
    ) == granted


@pytest.mark.parametrize("adapter_id", sorted(ra.SUPPORTED_ADAPTERS))
def test_every_adapter_renders_the_same_decision(adapter_id: str) -> None:
    granted = ra.render_adapter_worker_runtime_policy(adapter_id, card=_VALIDATION_CARD)
    reviewer_like = ra.render_adapter_worker_runtime_policy(
        adapter_id, card={"read_only": True}
    )
    assert instr._READ_ONLY_VALIDATION_RULE not in granted
    assert "you hold no validation tool" not in granted
    assert "validation_run" in granted
    assert instr._READ_ONLY_VALIDATION_RULE in reviewer_like
    assert granted == ra.render_adapter_worker_runtime_policy(
        adapter_id, card={"read_only": False, "validation": ["pytest"]}
    )


def _fake_cli(tmp_path: Path) -> tuple[Path, str | None]:
    fake = tmp_path / "claude"
    fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake.chmod(0o755)
    backend = ra.WINDOWS_APPCONTAINER_SANDBOX_BACKEND if os.name == "nt" else None
    return fake, backend


def _argv_lists(plan: ra.RuntimeAdapterPlan) -> tuple[list[str], list[str]]:
    argv = list(plan.argv)
    allowed = argv[argv.index("--allowedTools") + 1 : argv.index("--no-session-persistence")]
    denied = argv[argv.index("--disallowedTools") + 1 :]
    return allowed, denied


def test_the_launch_argv_carries_the_grant_only_when_asked(tmp_path: Path) -> None:
    fake, backend = _fake_cli(tmp_path)
    kwargs = dict(
        read_only=True,
        executable_overrides={"claude_cli": str(fake)},
        outer_sandbox_backend=backend,
    )
    plain = ra.build_runtime_command("claude_cli", "review this", tmp_path, **kwargs)
    granted = ra.build_runtime_command(
        "claude_cli", "run this", tmp_path, read_only_validation=True, **kwargs
    )
    via_adapter = ra.build_adapter_command(
        "claude_cli", "run this", tmp_path, read_only_validation=True, **kwargs
    )
    assert plain.argv and granted.argv, (plain.validation_reason, granted.validation_reason)
    plain_allowed, plain_denied = _argv_lists(plain)
    allowed, denied = _argv_lists(granted)
    assert _VALIDATION not in plain_allowed
    assert _VALIDATION in allowed
    assert set(allowed) - set(plain_allowed) == {_VALIDATION}
    assert "Write" not in allowed and "Edit" not in allowed
    assert not any(f in t for t in allowed for f in _FORBIDDEN_FRAGMENTS)
    assert set(ra.CLAUDE_WORKER_VALIDATION_SHELL_DENIES) <= set(denied)
    assert not (set(ra.CLAUDE_WORKER_VALIDATION_SHELL_DENIES) & set(plain_denied))
    assert "--no-session-persistence" in granted.argv
    assert _argv_lists(via_adapter) == (allowed, denied)


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_validation_run_completes_for_a_read_only_card_with_zero_changed_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The lane runs the card's declared command and leaves the tree untouched."""
    import dataclasses

    monkeypatch.setattr(os, "chmod", lambda *a, **k: None)
    if hasattr(os, "fchmod"):
        monkeypatch.setattr(os, "fchmod", lambda *a, **k: None)
    worktree = tmp_path / "worktree"
    (worktree / "tests").mkdir(parents=True)
    (worktree / "tests" / "test_x.py").write_text("def test_a():\n    assert True\n", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    command = "python -m pytest -q tests/test_x.py"
    packet = worker_workspace.worker_contract_packet_path(home)
    packet.write_text(
        json.dumps(
            {
                "schema_id": worker_workspace.WORKER_CONTRACT_PACKET_SCHEMA,
                "request_id": "req-ro-validation",
                "allowed_writes": [],
                "required_outputs": [],
                "allow_empty_required_outputs": [],
                "allow_unchanged_required_outputs": [],
                "validation": [command],
                "validation_roles": [],
                "read_only": True,
                "parent_baseline": {},
                "workspace_baseline": {},
                "inherited_rework_paths": [],
                "residual_contract_manifest": [],
            }
        ),
        encoding="utf-8",
    )
    ctx = dataclasses.replace(
        w.WorkerToolContext(
            task_id="TASK_RO",
            runner="claude_worker",
            topic="task_mcp",
            request_id="req-ro-validation",
            repo=worktree,
            authority_repo=tmp_path,
            source_graph_targets=(),
            session_topic="task_mcp",
            audit_ledger_path=None,
            audit_hmac_key_path=None,
            contract_packet_path=packet,
        ),
        contained_worker="windows_appcontainer",
        contained_worker_adapter="claude_cli",
    )
    seen: list[list[str]] = []

    def _run_validations(workspace, commands, **route):
        seen.append(list(commands))
        # The lane runs in the sandbox with caches in private temp; it writes nothing here.
        return [
            {
                "command": commands[0],
                "executed_argv": ["python", "-m", "pytest", "-q"],
                "returncode": 0,
                "duration_seconds": 0.1,
                "sandbox_backend": "windows_appcontainer",
                "stdout_head": "1 passed in 0.01s\n",
                "stdout_tail": "1 passed in 0.01s\n",
                "stdout_truncated": False,
                "stderr_head": "",
                "stderr_tail": "",
                "stderr_truncated": False,
            }
        ]

    monkeypatch.setattr(worker_workspace, "run_validations", _run_validations)
    before = _snapshot(worktree)

    result = w.validation_run(ctx, index="all")

    assert result["ok"] is True, result
    assert result["all_passed"] is True
    assert result["advisory_only"] is True
    assert seen == [[command]]
    after = _snapshot(worktree)
    assert after == before
    assert sorted(set(after) ^ set(before)) == []
    assert not (worktree / ".pytest_cache").exists()
    assert not list(worktree.rglob("__pycache__"))


@pytest.mark.parametrize(
    ("card_fields", "granted"),
    [
        (_VALIDATION_CARD, True),
        ({"read_only": True, "validation": []}, False),  # every quality-reviewer card
        ({"read_only": False, "validation": ["python -m pytest -q"]}, False),
    ],
)
def test_the_isolated_launch_passes_the_grant_to_the_adapter(
    world, monkeypatch: pytest.MonkeyPatch, card_fields: dict, granted: bool
) -> None:
    """The production launch, not only the adapter, must carry the grant."""
    mgr, _engine = _isolated_manager_through_claim(world, monkeypatch)
    world.cards[0].update(card_fields)
    build, seen = mgr._adapter_builder, []

    def recording(**kwargs):
        seen.append(kwargs)
        return build(**kwargs)

    mgr._adapter_builder = recording
    world.launch(mgr)

    assert len(seen) == 1
    assert seen[0]["read_only"] is card_fields["read_only"]
    assert seen[0].get("read_only_validation", False) is granted
