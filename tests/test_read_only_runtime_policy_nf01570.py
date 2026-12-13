"""NF-2026-01570: a read-only card's prompt must match its own tool list.

A read-only seat holds no ``aiworkhub_worker_validation_run`` -- its Claude tool
list never grants one -- yet the shared WORKER_RUNTIME_POLICY ordered every card
to run validation ONLY through that tool. The measured worker obeyed, was
refused, and stopped with zero audit content. The chosen fix shape is the
read-only prompt variant, not a tool grant: the sandbox/tool boundary is
unchanged, and every non-read-only render stays byte-identical.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import agent_tool_instructions as instr  # noqa: E402
from aiworkhub import process_launcher  # noqa: E402
from aiworkhub import runtime_adapters  # noqa: E402

# What the validation rule must still say after NF-2026-02653 reworded it: the
# runner and what it returns, both prohibitions, their reason, and the cache.
_VALIDATION_RULE_MEANING = (
    "run validation through aiworkhub_worker_validation_run",
    "card's own declared command",
    "bounded tail",
    "addressable by sha256",
    "Never retype a validation command",
    "never\ntype pytest, ruff or mypy into Bash",
    "unreceipted run the supervisor cannot read",
    "does not count",
    "cached receipt",
    "force=true",
)


def test_a_read_only_card_is_never_told_to_run_the_validation_tool() -> None:
    """NF-2026-01570: the read-only prompt names no validation tool at all."""
    policy = instr.render_worker_runtime_policy("claude_cli", read_only=True)
    assert "aiworkhub_worker_validation_run" not in policy
    # Not even the exit-preflight exception that depends on the runner.
    assert "validation_run" not in policy
    assert "this card is read-only" in policy
    assert "aiworkhub_worker_ai_tools__nothing" not in policy


def test_the_default_seat_still_routes_validation_through_the_bounded_runner() -> None:
    for adapter_id in (None, "claude_cli", "opencode_cli"):
        default = instr.render_worker_runtime_policy(adapter_id)
        assert default == instr.render_worker_runtime_policy(
            adapter_id, read_only=False
        )
        assert "run validation through aiworkhub_worker_validation_run" in default


def test_the_read_only_text_agrees_with_the_read_only_tool_list() -> None:
    read_only = set(runtime_adapters.claude_allowed_tools(read_only=True))
    granted = set(runtime_adapters.claude_allowed_tools(read_only=False))
    assert not any(tool.endswith("validation_run") for tool in read_only)
    assert any(tool.endswith("validation_run") for tool in granted)


def test_build_worker_prompt_matches_the_card_seat() -> None:
    def _stable_prefix(card: dict) -> str:
        prompt = process_launcher.build_worker_prompt(
            task_id="T1", runner="claude_worker", topic="coding", card=card
        )
        return prompt.split("\n\nTASK_CONTRACT_JSON:\n", 1)[0]

    read_only = _stable_prefix({"read_only": True})
    assert "aiworkhub_worker_validation_run" not in read_only
    assert "this card is read-only" in read_only
    granted = _stable_prefix({"read_only": False})
    assert "run validation through aiworkhub_worker_validation_run" in granted


def test_the_read_only_render_differs_only_by_the_validation_units() -> None:
    """The validation rule is one unit, stated once, and the read-only seat
    swaps exactly that unit and drops the exit-preflight exception that names
    the absent runner; every other byte of the prefix is shared.

    NF-2026-02653 rewrote the rule's wording (no "ONLY", the reason stated next
    to the prohibition), so the old byte copy that pinned the NF-2026-01570
    move is replaced by this structural pin.
    """
    default = instr.render_worker_runtime_policy()
    assert default == instr.WORKER_RUNTIME_POLICY
    assert default.count(instr._WORKER_VALIDATION_RULE) == 1
    assert default.count(instr._EXIT_PREFLIGHT_AUTO_ATTACH) == 1
    for meaning in _VALIDATION_RULE_MEANING:
        assert meaning in instr._WORKER_VALIDATION_RULE, meaning
    read_only = instr.render_worker_runtime_policy(read_only=True)
    expected = default.replace(
        instr._WORKER_VALIDATION_RULE, instr._READ_ONLY_VALIDATION_RULE
    ).replace(instr._EXIT_PREFLIGHT_AUTO_ATTACH, "")
    # NF-2026-02655: the blocker-report rule names a write-seat tool the
    # read-only seat does not hold, so it is the one other unit dropped.
    assert default.count(instr._WORKER_BLOCKER_RULE) == 1
    expected = expected.replace(f"{instr._WORKER_BLOCKER_RULE}\n", "")
    assert read_only == expected
    assert "validation_run" not in read_only
