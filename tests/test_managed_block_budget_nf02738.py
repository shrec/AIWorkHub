"""NF-2026-02738: the managed block is rendered per seat, states each rule
once, fits a measured budget and names the one generated reference document
that holds the full policy; an upgrade refreshes a stale block and removes the
known legacy sections older versions wrote outside the markers.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import sys
from collections import Counter
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import agent_tool_instructions as instr  # noqa: E402
from aiworkhub import runtime_adapters  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parents[1]
_LEGACY = "Continuous Source Graph Workflow (All Models)"


def _generic_claude_blocks() -> dict[str, str]:
    """The hosted Claude manager block, both manager-edit variants."""
    return {
        f"script={script}": instr.render_seat_block("CLAUDE.md", manager_edit_script=script)
        for script in (True, False)
    }


def _every_seat_block() -> dict[str, str]:
    return {
        f"{provider}:script={script}:self={self_hosting}": instr.render_seat_block(
            provider, manager_edit_script=script, self_hosting=self_hosting,
        )
        for provider in instr.PROVIDERS
        for script in (True, False)
        for self_hosting in (True, False)
    }


def _managed_block(text: str) -> str:
    start = text.index(instr.START)
    end = text.index(instr.END, start) + len(instr.END)
    return text[start:end].strip() + "\n"


def test_generic_claude_manager_block_fits_the_budget() -> None:
    for label, block in _generic_claude_blocks().items():
        assert len(block) <= instr.CLAUDE_SEAT_MAX_CHARS, (label, len(block))


def test_the_budget_leaves_room_for_the_derived_vocabulary() -> None:
    """The prohibition is derived from the enforced tuple: one more realistic
    command must still fit, or growing the vocabulary would break the cap."""
    original = runtime_adapters.RAW_DISCOVERY_DENIED_COMMANDS
    try:
        runtime_adapters.RAW_DISCOVERY_DENIED_COMMANDS = (*original, "ripgrep")
        reloaded = importlib.reload(instr)
        for script in (True, False):
            block = reloaded.render_seat_block("CLAUDE.md", manager_edit_script=script)
            assert "ripgrep" in block
            assert len(block) <= reloaded.CLAUDE_SEAT_MAX_CHARS, (script, len(block))
    finally:
        runtime_adapters.RAW_DISCOVERY_DENIED_COMMANDS = original
        importlib.reload(instr)


def test_claude_manager_block_carries_no_worker_or_codex_seat_rules() -> None:
    policy = instr.POLICY
    worker_only = {
        "Worker Order:",
        *(f"{idx}. {step}." for idx, step in enumerate(policy.worker_order, start=1)),
    }
    # The Codex/Copilot seat's protocol lines: the Claude preamble states its
    # own version of each, so none of them belongs in the Claude block.
    codex_only = {
        f"- {line}"
        for line in (policy.adaptive[1], *policy.source_graph[2:4], *policy.semantic_edit)
    }
    for label, block in {
        **_generic_claude_blocks(),
        "self": instr.render_seat_block("CLAUDE.md", self_hosting=True),
    }.items():
        lines = set(block.splitlines())
        assert not lines & worker_only, label
        assert not lines & codex_only, label
        assert "aiworkhub_worker_" not in block, label
        assert "Codex" not in block, label
        assert "Manager Order:" not in block, label
        # The manager rules themselves are all there.
        for rule in policy.role:
            assert f"- {rule}" in lines, (label, rule)


def test_no_rule_line_appears_twice_in_any_rendered_block() -> None:
    for label, block in _every_seat_block().items():
        counts = Counter(line for line in block.splitlines() if line.strip())
        assert [line for line, n in counts.items() if n > 1] == [], label


def test_the_source_graph_rules_are_stated_once_per_block() -> None:
    """The repeated Source Graph lines across manager startup, the Source Graph
    gate and Adaptive use are gone: each block states each rule once."""
    for label, block in _every_seat_block().items():
        assert block.count(instr.RAW_DISCOVERY_COMMANDS) == 1, label
        assert block.count("outrank") == 1, label
        assert block.lower().count("re-query") == 1, label
        assert "workflow_stage=orientation" not in block, label


def test_the_block_names_the_reference_doc_in_one_line() -> None:
    """Only a self-hosting block names the doc: it is generated in the
    AIWorkHub source repo alone, so a hosted repo's block would dangle."""
    for label, block in _every_seat_block().items():
        naming = [line for line in block.splitlines() if instr.REFERENCE_DOC in line]
        assert len(naming) == (1 if label.endswith(":self=True") else 0), label
    assert instr.REFERENCE_DOC in instr.DERIVED_ARTIFACTS


def test_a_hosted_block_never_names_the_reference_doc() -> None:
    for provider in instr.PROVIDERS:
        for script in (True, False):
            hosted = instr.render_seat_block(provider, manager_edit_script=script, self_hosting=False)
            assert instr.REFERENCE_DOC not in hosted, (provider, script)
            own = instr.render_seat_block(provider, manager_edit_script=script, self_hosting=True)
            assert instr.REFERENCE_DOC in own, (provider, script)


_WORKER_SPLIT_LINE = "Direct Claude chats use manager tools; launched task workers use worker tools."


def test_claude_block_tells_an_inheriting_worker_to_use_worker_tools() -> None:
    """A claude_cli worker's worktree sits under the canonical repo, so Claude
    Code loads the canonical CLAUDE.md through the parent-directory walk; this
    one line keeps that worker off the manager tools."""
    for label, block in {
        **_generic_claude_blocks(),
        "self": instr.render_seat_block("CLAUDE.md", self_hosting=True),
    }.items():
        assert block.count(_WORKER_SPLIT_LINE) == 1, label
    for label, block in _generic_claude_blocks().items():
        assert len(block) <= instr.CLAUDE_SEAT_MAX_CHARS, (label, len(block))


def test_the_reference_doc_is_the_full_generated_policy() -> None:
    self_hosting = instr.aiworkhub_source_repo(_REPO_ROOT)
    canonical = instr.render_canonical(self_hosting=self_hosting)
    doc = (_REPO_ROOT / instr.REFERENCE_DOC).read_bytes().decode("utf-8")
    assert doc == canonical
    # The full policy keeps what the per-seat blocks leave out.
    for section in ("Worker Order:", "Adaptive use:", "Source Graph gate:", "KB:"):
        assert section in canonical, section


def test_checked_in_files_carry_their_seat_block() -> None:
    self_hosting = instr.aiworkhub_source_repo(_REPO_ROOT)
    for provider in instr.PROVIDERS:
        on_disk = (_REPO_ROOT / provider).read_bytes().decode("utf-8")
        expected = instr.render_seat_block(provider, self_hosting=self_hosting)
        assert _managed_block(on_disk) == expected, provider
        assert instr.render_projection(provider, self_hosting=self_hosting) == expected


def test_eval_artifacts_record_the_seat_render() -> None:
    canonical = instr.render_canonical(self_hosting=True).encode("utf-8")
    for artifact in (
        "eval/aiworkhub_agent_tool_instruction_generator_b816_v2.json",
        "eval/aiworkhub_agent_tool_instruction_activation_b821_v1.json",
    ):
        recorded = json.loads((_REPO_ROOT / artifact).read_text(encoding="utf-8"))
        assert recorded["canonical_bytes"] == len(canonical), artifact
        assert recorded["canonical_sha256"] == hashlib.sha256(canonical).hexdigest(), artifact
        for provider in instr.PROVIDERS:
            block = instr.render_seat_block(provider, self_hosting=True).encode("utf-8")
            row = recorded["projections"][provider]
            assert row["bytes"] == len(block), (artifact, provider)
            assert row["sha256"] == hashlib.sha256(block).hexdigest(), (artifact, provider)


def test_worker_prompt_still_carries_the_worker_rules() -> None:
    policy = instr.render_worker_runtime_policy()
    assert instr.WORKER_SUBSTITUTION_BLOCK in policy
    assert "aiworkhub_worker_source_graph_query" in policy
    assert instr.START not in policy
    assert instr.REFERENCE_DOC not in policy


# ---------------------------------------------------------------------------
# Upgrade: refresh a stale block, remove known legacy sections, touch nothing
# else.
# ---------------------------------------------------------------------------

def test_upgrade_rewrites_a_stale_codex_block_and_removes_the_legacy_section() -> None:
    user_before = "# My project\n\nOwner notes stay.\n\n"
    stale = (
        f"{instr.START}\nTarget: CLAUDE.md\n# AIWorkHub MCP tool-use policy\n"
        f"Old rule.\nStop at Codex review.\n{instr.END}"
    )
    legacy = (
        f"\n\n## {_LEGACY}\n"
        "- Always query Source Graph before reading code.\n"
        "- Re-query whenever the edit scope changes.\n"
    )
    user_after = "\n## Owner appendix\nKeep this too.\n"
    owner = user_before + stale + legacy + user_after
    block = instr.render_seat_block("CLAUDE.md")

    plan = instr.build_apply_plan("CLAUDE.md", owner)
    assert plan["ok"] is True
    assert plan["reason"] == "replace_managed_block"
    assert plan["stripped_legacy_sections"] == [_LEGACY]
    assert plan["inspection"]["block_current"] is False
    assert plan["inspection"]["block_sha256_current"] != plan["inspection"]["block_sha256_expected"]
    planned = plan["planned_text"]
    assert planned == user_before + block.rstrip() + "\n" + user_after
    assert planned.startswith(user_before)
    assert planned.endswith(user_after)
    assert "Stop at Codex review." not in planned
    assert _LEGACY not in planned

    again = instr.build_apply_plan("CLAUDE.md", planned)
    assert again["planned_text"] == planned
    assert again["stripped_legacy_sections"] == []
    assert again["inspection"]["block_current"] is True


def test_a_section_that_matches_no_legacy_heading_is_never_touched() -> None:
    block = instr.render_seat_block("AGENTS.md")
    mine = "\n## Continuous Source Graph Workflow (My Notes)\n- my own reminder\n"
    owner = block + mine
    plan = instr.build_apply_plan("AGENTS.md", owner)
    assert plan["ok"] is True
    assert plan["planned_text"] == owner
    assert plan["stripped_legacy_sections"] == []


def test_legacy_section_before_the_block_keeps_crlf_owner_text() -> None:
    block = instr.render_seat_block(".github/copilot-instructions.md")
    owner_before = "# Notes\r\nmine\r\n\r\n"
    legacy = f"### {_LEGACY}\r\n- old rule\r\n\r\n"
    plan = instr.build_apply_plan(".github/copilot-instructions.md", owner_before + legacy + block)
    assert plan["ok"] is True
    assert plan["planned_text"] == owner_before + block
    assert plan["stripped_legacy_sections"] == [_LEGACY]


def test_strip_legacy_sections_stops_at_the_next_heading_of_its_level() -> None:
    text = (
        "intro\n"
        f"## {_LEGACY}\n"
        "body\n"
        "### nested detail\n"
        "more body\n"
        "## Next owner section\n"
        "kept\n"
    )
    kept, removed = instr.strip_legacy_sections(text)
    assert removed == (_LEGACY,)
    assert kept == "intro\n## Next owner section\nkept\n"
    assert instr.strip_legacy_sections(kept) == (kept, ())


def test_legacy_strip_keeps_every_other_owner_byte() -> None:
    """Only the legacy section and the one blank separator line after it go;
    the owner's surrounding text, its trailing blank line included, stays."""
    legacy = f"## {_LEGACY}\n- Always query Source Graph before reading code.\n- Re-query on scope change."
    owner = "Intro\n\n" + legacy + "\n\nOutro\n\n"
    for provider in instr.PROVIDERS:
        block = instr.render_seat_block(provider)
        # Legacy in the middle of owner text written after the block.
        plan = instr.build_apply_plan(provider, block + owner)
        assert plan["ok"] is True, provider
        assert plan["stripped_legacy_sections"] == [_LEGACY], provider
        assert plan["planned_text"] == block + "Intro\n\n" + "Outro\n\n", provider
        # The same owner text before the block.
        plan = instr.build_apply_plan(provider, owner + block)
        assert plan["ok"] is True, provider
        assert plan["planned_text"] == "Intro\n\n" + "Outro\n\n" + block, provider


def test_a_legacy_section_alone_after_the_block_leaves_one_line_end() -> None:
    block = instr.render_seat_block("AGENTS.md")
    plan = instr.build_apply_plan("AGENTS.md", block + f"\n## {_LEGACY}\n- old rule\n")
    assert plan["ok"] is True
    assert plan["planned_text"] == block
