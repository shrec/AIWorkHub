"""NF-2026-03330: a Bash or PowerShell refusal says nothing ran; the edit rules name the manager script only where it exists."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(_SRC))

from aiworkhub import tool_guard_hook  # noqa: E402

NOTHING = "Nothing in this command ran."
UNINDEXED = "reports the target unindexed."
SHELL = ("Bash", "PowerShell")
WORKTREE_ID = "aba4ebf8b74346b5b8c8f6052820de87"
WORKTREE = ".aiworkhub/runtime/worktrees/" + WORKTREE_ID + "/worktree"
MANAGER_SCRIPT = "scripts/manager_semantic_edit.py"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Indexed source and a runtime file; no manager script unless a test adds one."""
    root = tmp_path / "repo"
    files = {
        "src/aiworkhub/core.py": "def core(): return 1",
        "src/x.py": "foo = 1",
        ".aiworkhub/runtime/x.json": "{}",
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    return root.resolve()


def _deny(root: Path, tool: str, tool_input: dict[str, Any]) -> str:
    verdict = tool_guard_hook.decide(tool, tool_input, root)
    assert verdict is not None, (tool, tool_input)
    return verdict[1]


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Bash", {"command": "grep -rn foo src"}),
        ("PowerShell", {"command": "Get-Content src/aiworkhub/core.py"}),
    ],
)
def test_a_shell_refusal_says_nothing_ran_right_after_its_first_sentence(
    repo: Path, tool: str, tool_input: dict[str, Any]
) -> None:
    reason = _deny(repo, tool, tool_input)

    assert f"is denied. {NOTHING} " in reason
    assert len(reason) <= tool_guard_hook.REASON_MAX_CHARS
    assert reason.endswith(UNINDEXED)


def test_read_edit_and_write_refusals_never_say_nothing_ran(repo: Path) -> None:
    cases = [
        ("Read", {"file_path": str(repo / "src/aiworkhub/core.py")}),
        (
            "Edit",
            {"file_path": str(repo / "src/x.py"), "old_string": "foo = 1", "new_string": "foo = 2"},
        ),
        ("Write", {"file_path": str(repo / "src/aiworkhub/core.py"), "content": "x = 2"}),
    ]
    for tool, tool_input in cases:
        reason = _deny(repo, tool, tool_input)

        assert NOTHING not in reason, (tool, reason)
        assert reason.endswith(UNINDEXED), (tool, reason)


@pytest.mark.parametrize("script", [False, True])
def test_the_edit_rules_name_the_manager_script_only_where_it_exists(repo: Path, script: bool) -> None:
    if script:
        (repo / "scripts").mkdir()
        (repo / "scripts" / "manager_semantic_edit.py").write_bytes(b'# manager')
    edit = _deny(
        repo,
        "Edit",
        {"file_path": str(repo / "src/x.py"), "old_string": "foo = 1", "new_string": "foo = 2"},
    )
    write = _deny(repo, "Write", {"file_path": str(repo / "src/aiworkhub/core.py"), "content": "x = 2"})

    for reason, rule in ((edit, "R6"), (write, "R7")):
        assert reason.startswith(f"AIWorkHub tool guard {rule}:")
        assert "aiworkhub_worker_semantic_edit_prepare then aiworkhub_worker_semantic_edit_apply" in reason
        assert "aiworkhub_manager_semantic_edit_apply (1 call)" in reason
        assert (MANAGER_SCRIPT in reason) is script, reason
        assert "{script}" not in reason
        assert NOTHING not in reason
        assert len(reason) <= tool_guard_hook.REASON_MAX_CHARS
        assert reason.endswith(UNINDEXED)


@pytest.mark.parametrize("script", [False, True])
@pytest.mark.parametrize("tool", ["Bash", "PowerShell", "Read", "Edit", "Write"])
@pytest.mark.parametrize("rule", list(tool_guard_hook._REASONS))
def test_every_rule_text_stays_within_budget_and_closes(
    rule: str, tool: str, script: bool
) -> None:
    target = "src/" + "t" * 5000 + ".py"
    pattern = "p" * 5000

    reason = tool_guard_hook._reason(rule, target, pattern, script, tool)

    assert len(reason) <= tool_guard_hook.REASON_MAX_CHARS, reason
    assert (NOTHING in reason) is (tool in SHELL), reason
    if tool in SHELL:
        assert f"is denied. {NOTHING} " in reason, reason
    assert target not in reason
    if rule == "R8":
        assert reason.endswith(("(1 call).", MANAGER_SCRIPT + ".")), reason
    elif rule == "R9":
        assert reason.endswith("Stop-Process -Id <pid>."), reason
    else:
        assert reason.endswith(UNINDEXED), reason


@pytest.mark.parametrize("rule", list(tool_guard_hook._REASONS))
def test_a_worktree_mirror_refusal_keeps_the_sentence_and_the_closing(rule: str) -> None:
    short = tool_guard_hook._reason(rule, WORKTREE + "/src/aiworkhub/core.py", "p", False, "Bash")
    long = tool_guard_hook._reason(rule, WORKTREE + "/" + "t" * 5000 + ".py", "p", False, "Bash")

    assert "is denied. " + NOTHING + " Use git --no-optional-locks -C " in short, short
    for reason in (short, long):
        assert len(reason) <= tool_guard_hook.REASON_MAX_CHARS, reason
        assert reason.endswith(UNINDEXED), reason
    read = tool_guard_hook._reason(rule, WORKTREE + "/src/aiworkhub/core.py", "p", False, "Read")
    assert NOTHING not in read


def test_the_r8_reason_for_a_read_names_bodygrep() -> None:
    reason = tool_guard_hook._reason("R8", "src/x/scratch.py", "p", False, "Read")

    assert '"bodygrep"' in reason, reason
