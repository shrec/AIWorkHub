"""NF-2026-03261: Source Graph always reaches the initial prompt; AI memory/KB
only on a declared query; the rework pointer says the session got nothing."""

from __future__ import annotations

import json

from aiworkhub import project_context, worker_context_budget as budget

_MARKER = budget.PROJECT_CONTEXT_BUNDLE_MARKER


def _bundle(evidence: dict) -> str:
    payload = {
        "context_budget": {"max_bytes": 1, "original_bytes": 1, "original_sha256": "0" * 64},
        "evidence": evidence,
        "repo_identity": {"repo_id": "repo_x", "scope_root": "."},
        "schema_id": "aiworkhub.task_mcp.project_context_bundle.v2",
    }
    return _MARKER + json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _evidence(source_graph_bytes: int) -> dict:
    return {
        "development_rules": {"rules": "r" * 6300},
        "project_tools": "t" * 2000,
        "source_graph": {"content": "s" * source_graph_bytes},
    }


def test_source_graph_with_project_tools_is_present_not_omitted() -> None:
    for size in (7500, 8000, 8192):
        rendered = budget.budget_initial_project_context(_bundle(_evidence(size)), {})
        sections = budget.rendered_context_sections(rendered.text)
        assert "source_graph" in sections["present"], size
        assert "source_graph" not in sections["omitted"], size
        assert not rendered.over_budget


def test_cap_holds_project_tools_at_its_own_cap_and_a_full_packet() -> None:
    evidence = _evidence(project_context.SOURCE_GRAPH_ORIENTATION_BYTES)
    evidence["project_tools"] = "t" * project_context.TOOL_CAPS["project_tools"]["bytes"]
    for name in ("session", "skills", "ai_memory", "kb"):
        evidence[name] = {"rows": "y" * 4000}  # too big to fit: becomes a pointer
    rendered = budget.budget_initial_project_context(_bundle(evidence), {"topic": "q" * 120})
    sections = budget.rendered_context_sections(rendered.text)
    assert "source_graph" in sections["present"]
    assert "project_tools" in sections["present"]
    assert not rendered.over_budget


def test_section_that_still_does_not_fit_keeps_its_pointer() -> None:
    evidence = _evidence(budget.MAX_INITIAL_PROJECT_CONTEXT_BYTES)
    rendered = budget.budget_initial_project_context(_bundle(evidence), {})
    sections = budget.rendered_context_sections(rendered.text)
    assert "source_graph" in sections["omitted"]
    assert "development_rules" in sections["present"]


def _card(**project_context_extra) -> dict:
    return {
        "title": "Worker prompt: only a declared query",
        "topic": "worker-context",
        "task_type": "code",
        "project_context": {
            "required": True,
            "task_type": "code",
            "source_graph": {"mode": "focus", "query": "x", "budget": 48},
            "session": {"topic": "t", "limit": 8},
            **project_context_extra,
        },
    }


def test_default_title_topic_query_is_not_a_declared_query() -> None:
    derived = "Worker prompt: only a declared query worker-context"
    card = _card(ai_memory={"query": derived, "limit": 5}, kb={"query": derived, "limit": 5})
    contract = project_context._validate_contract(card)
    assert contract["ai_memory"] is None
    assert contract["kb"] is None


def test_declared_query_is_kept_with_its_rows() -> None:
    card = _card(
        ai_memory={"query": "release gate history", "limit": 3},
        kb={"query": "release gate history", "limit": 4},
    )
    contract = project_context._validate_contract(card)
    assert contract["ai_memory"] == {"query": "release gate history", "limit": 3}
    assert contract["kb"] == {"query": "release gate history", "limit": 4}


def test_rework_pointer_does_not_claim_delivery() -> None:
    bundle = _bundle({**_evidence(7500), "kb": {"rows": "k" * 3000}, "ai_memory": {"rows": "m" * 3000}})
    rendered = budget.rework_project_context_pointer(bundle, {"topic": "worker-context"})
    assert "unchanged_context_already_delivered" not in rendered.text
    pointer = json.loads(rendered.text[len(budget.PROJECT_CONTEXT_POINTER_MARKER):])
    assert pointer["omitted_reason"] == budget.REWORK_OMITTED_REASON
    assert pointer["note"] == budget.REWORK_NOT_DELIVERED_NOTE
    assert "did not receive" in pointer["note"]
    assert pointer["bundle_sha256"] and pointer["bundle_bytes"] > 0
    assert any(hint.get("tool") for hint in pointer["retrieve"])
    assert rendered.budgeted_bytes <= budget.MAX_REWORK_PROJECT_CONTEXT_BYTES
    assert not rendered.over_budget
