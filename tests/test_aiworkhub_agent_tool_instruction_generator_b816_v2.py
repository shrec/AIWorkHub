from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import agent_tool_instructions as instr  # noqa: E402


def test_canonical_order_is_exact_and_compact() -> None:
    # Re-pinned for audit startup-5: one sequence per seat, receipt steps only
    # on the worker side (see tests/test_agent_tool_instructions.py).
    text = instr.render_canonical()
    expected = [
        "Manager Order:",
        "1. aiworkhub_manager_source_graph_query.",
        "2. aiworkhub_manager_session_current_state.",
        "3. aiworkhub_manager_ai_memory_search.",
        "4. aiworkhub_manager_kb_search/get/related.",
        "5. aiworkhub_manager_context_graph_search, aiworkhub_manager_context_graph_range and aiworkhub_manager_context_graph_related when enabled.",
        "6. launch, review and close cards through the manager task tools.",
        "Worker Order:",
        "1. the coordinator records the injected bundle receipt; do not print it.",
        "2. aiworkhub_worker_source_graph_query.",
        "3. aiworkhub_worker_session_current_state.",
        "4. aiworkhub_worker_ai_memory_search.",
        "5. aiworkhub_worker_kb_search/get/related.",
        "6. never Context Graph.",
        "7. execute exact card action and validation.",
    ]
    positions = [text.index(item) for item in expected]
    assert positions == sorted(positions)
    assert len(text.encode("utf-8")) <= instr.CANONICAL_MAX_BYTES


def test_adaptive_invocation_without_empty_ceremony() -> None:
    text = instr.render_canonical()
    assert "Role-specific AIWorkHub MCP tools are mandatory for managers and workers" in text
    assert "repo and repo_id outrank cwd, workspace_roots, environment_context" in text
    assert "never inspect the hinted repo as fallback" in text
    assert "Task MCP receipt is always required; Source Graph is required for code tasks." in text
    assert "run only when the card requests them or the task is non-trivial" in text
    assert "Do not make empty irrelevant calls" in text


def test_source_graph_required_blocks_raw_discovery_fallback() -> None:
    text = instr.render_canonical()
    assert "source_graph_required is true" in text
    assert "stop if its bundle is unavailable, empty, stale or unacknowledged" in text
    for forbidden in ("grep", "rg", "find", "tree", "broad cat/sed", "recursive listing"):
        assert forbidden in text
    assert "while Source Graph can index/process the target" in text
    assert "only after Source Graph reports that target unsupported or unindexed" in text
    assert "record that reason" in text


def test_source_graph_policy_requires_continuous_adaptive_use() -> None:
    text = instr.render_canonical()
    assert "Re-query whenever the active symbol" in text
    assert "Start with focus/slice" in text
    assert "bodygrep for indexed literal/body text" in text
    assert "one preflight query is not continuous use" in text


def test_semantic_edit_section_is_mandatory_and_bounded() -> None:
    """Audit edit-1 (2026-09-08): the generated canonical now carries the
    semantic-edit mandate, its named exceptions, and the rule that prepare is
    an edit step rather than a reader. It replaced the two Source Graph lines
    that said less, so the byte caps did not move."""
    text = instr.render_canonical()
    assert "Semantic edit (mandatory):" in text
    assert "aiworkhub_worker_semantic_edit_prepare then _apply" in text
    assert "smallest verified range" in text
    assert "a whole-file rewrite is not an editing strategy" in text
    assert "Exceptions: a new file" in text
    assert "record which one applies, never a silent raw edit" in text
    assert "prepare is an edit step, not a reader" in text
    assert "For edits prefer" not in text
    assert text.index("Source Graph gate:") < text.index("Semantic edit (mandatory):")
    assert text.index("Semantic edit (mandatory):") < text.index("Exact-command exception:")
    assert len(text.encode("utf-8")) <= instr.CANONICAL_MAX_BYTES


def test_exact_validation_exception_is_not_discovery_escape_hatch() -> None:
    text = instr.render_canonical()
    assert "Exact validation/build/test commands named by the card are allowed." in text
    assert "Exact known-path reads from the card or Source Graph are allowed" in text
    assert 'through Source Graph mode="file" with an exact START-END window' in text
    assert "never a built-in Read, and never reread an unchanged range" in text
    assert "use a bounded read" not in text
    assert "they are not broad discovery" in text


def test_session_memory_kb_are_tool_use_only_and_zero_hit_is_bounded() -> None:
    text = instr.render_canonical()
    assert "Never store secrets or fabricate session evidence." in text
    assert "issue one bounded task-specific query" in text
    assert "Do not query legacy memory files directly." in text
    assert "After a zero hit, do not repeat the query unless task scope changes." in text
    assert "authoritative project contracts/docs" in text


def test_context_graph_is_manager_only_and_adaptive() -> None:
    text = instr.render_canonical()
    assert "Manager Context Graph:" in text
    for tool_name in instr.MANAGER_CONTEXT_GRAPH_TOOL_NAMES:
        assert tool_name in text
    for trigger in ("non-trivial continuation", "compaction", "handoff", "prior-conversation"):
        assert trigger in text
    assert "Workers never query or write Context Graph" in text
    assert "Disabled or zero-hit is not failure" in text
    assert "no empty ceremonial calls" in text


def test_three_provider_projections_derive_from_same_policy_and_stay_bounded() -> None:
    canonical = instr.render_canonical()
    rendered = instr.render_all()
    assert tuple(rendered) == instr.PROVIDERS
    for provider, text in rendered.items():
        assert provider in text
        # NF-2026-02738: each provider block is its per-seat render; the full
        # canonical is the reference document, which only a self-hosting block
        # names (a hosted repo never has that file).
        assert text == instr.render_seat_block(provider)
        assert canonical not in text
        assert instr.REFERENCE_DOC not in text
        assert instr.REFERENCE_DOC in instr.render_seat_block(provider, self_hosting=True)
        assert text.count(instr.START) == 1
        assert text.count(instr.END) == 1
        assert len(text.encode("utf-8")) <= instr.PROJECTION_MAX_BYTES
    assert instr.CLAUDE_MANAGER_PREAMBLE in rendered["CLAUDE.md"]
    assert instr.CLAUDE_MANAGER_PREAMBLE not in rendered["AGENTS.md"]
    assert instr.CLAUDE_MANAGER_PREAMBLE not in rendered[".github/copilot-instructions.md"]


def test_claude_projection_starts_with_manager_graph_loop() -> None:
    text = instr.render_projection("CLAUDE.md")
    preamble_at = text.index("Claude Code manager startup")
    canonical_at = text.index("# AIWorkHub MCP tool-use policy")
    assert preamble_at < canonical_at
    for required in (
        # NF-2026-02738: the startup lines were tightened to fit
        # CLAUDE_SEAT_MAX_CHARS; each rule is still stated once.
        "First, call aiworkhub_manager_bootstrap",
        "call aiworkhub_manager_bootstrap",
        "verified repository outranks cwd",
        "switch/reload the route",
        "aiworkhub_manager_source_graph_query first (focus/slice)",
        # NF-2026-02738: "workflow_stage=orientation" contradicted the
        # server-inference rule and was dropped from the per-seat block.
        "report the MCP problem, never bypass AIWorkHub",
        'Seat duties: the "Manager role:" rules below.',
    ):
        assert required in text
    assert 'mode="file"' in text
    assert "exact bounded path/range" not in text


def test_unsupported_provider_fails_closed() -> None:
    with pytest.raises(ValueError, match="unsupported_provider"):
        instr.render_projection("README.md")  # type: ignore[arg-type]


def test_managed_blocks_are_idempotent_and_preserve_owner_text() -> None:
    owner = "# Local notes\n\nKeep this.\n"
    first = instr.build_apply_plan("AGENTS.md", owner)
    assert first["ok"] is True
    assert first["reason"] == "append_managed_block"
    assert first["planned_text"].startswith(owner)
    second = instr.build_apply_plan("AGENTS.md", first["planned_text"])
    assert second["ok"] is True
    assert second["reason"] == "replace_managed_block"
    assert second["planned_text"] == first["planned_text"]
    assert "Keep this." in second["planned_text"]


def test_corrupt_or_duplicate_markers_fail_closed_without_mutation() -> None:
    corrupt = f"owner\n{instr.START}\nold\n"
    duplicate = f"{instr.START}\nold\n{instr.END}\n{instr.START}\nold2\n{instr.END}\n"
    for text in (corrupt, duplicate):
        plan = instr.build_apply_plan("CLAUDE.md", text)
        assert plan["ok"] is False
        assert plan["reason"] == "managed_block_marker_corrupt_or_duplicate"
        assert plan["planned_text"] == text
        assert plan["current_text"] == text


def test_diff_api_is_non_mutating() -> None:
    owner = "# Copilot\n"
    diff = instr.diff_projection(".github/copilot-instructions.md", owner)
    assert "--- a/.github/copilot-instructions.md" in diff
    assert "+++ b/.github/copilot-instructions.md" in diff
    assert instr.START in diff


def test_eval_artifact_matches_rendered_policy() -> None:
    path = Path(__file__).resolve().parents[1] / "eval" / "aiworkhub_agent_tool_instruction_generator_b816_v2.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schema_id"] == "aiworkhub.task_mcp.agent_tool_instruction_generator_b816_v2.eval.v1"
    assert payload["canonical_sha256"] == payload["projections"]["AGENTS.md"]["canonical_sha256"]
    # The eval artifact records this repository's render: the AIWorkHub source
    # repository, so the self-hosting overlay is asked for explicitly.
    assert payload["canonical_bytes"] == len(instr.render_canonical(self_hosting=True).encode("utf-8"))
    for provider in instr.PROVIDERS:
        assert payload["projections"][provider]["bytes"] == len(
            instr.render_projection(provider, self_hosting=True).encode("utf-8")
        )
