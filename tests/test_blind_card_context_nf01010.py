"""NF-2026-01010: a ``project_context.blind`` card's worker sees only its contract.

The existing pipeline is gated, not duplicated: the validator owns the flag,
``collect_project_context`` returns an empty bundle without reading any
evidence, the prompt carries no project-context section, and the worker MCP's
AI Memory / KB / session tools refuse with one typed code while Source Graph
stays available.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import process_launcher, project_context  # noqa: E402
from aiworkhub import worker_ai_tools_mcp as wt  # noqa: E402

REFUSED = "blind_card_context_refused"


def _card(**context_extra: object) -> dict:
    return {
        "task_id": "TASK_BLIND",
        "runner": "claude_worker_blind",
        "topic": "blind_annotation",
        "objective": "Annotate the shard.",
        "allowed_writes": ["src/a.py"],
        "project_context": {
            "required": True,
            "task_type": "code",
            "source_graph": {
                "mode": "focus", "query": "annotate", "budget": 32,
                "targets": ["src/a.py"],
            },
            "session": {"topic": "scorer admission rule", "limit": 3},
            "ai_memory": {"query": "scorer admission rule", "limit": 2},
            "kb": {"query": "scorer admission rule", "limit": 2},
            **context_extra,
        },
    }


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    return repo


def _forbid_evidence_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("blind card read project evidence")

    for name in (
        "_source_graph_direct", "_development_rules_section", "_skills_section",
        "_project_tools_section",
    ):
        monkeypatch.setattr(project_context, name, boom)
    for name in ("session_current_state", "ai_memory_search", "kb_search"):
        monkeypatch.setattr(project_context._worker_tools, name, boom)


@pytest.mark.parametrize("value", ["true", 1, 0, None, [], {}])
def test_non_boolean_blind_is_refused_by_the_validator(tmp_path, value):
    with pytest.raises(
        project_context.ProjectContextError, match=r"^project_context\.blind_must_be_bool$"
    ):
        project_context._validate_contract(_card(blind=value), _repo(tmp_path))


def test_unflagged_contract_is_unchanged(tmp_path):
    repo = _repo(tmp_path)
    absent = project_context._validate_contract(_card(), repo)
    explicit_false = project_context._validate_contract(_card(blind=False), repo)
    assert "blind" not in absent
    assert explicit_false == absent
    assert project_context._validate_contract(_card(blind=True), repo) == {**absent, "blind": True}


def test_reserved_blind_session_topic_is_refused_on_a_card(tmp_path):
    card = _card()
    card["project_context"]["session"]["topic"] = wt.BLIND_CARD_SESSION_TOPIC
    with pytest.raises(
        project_context.ProjectContextError, match=r"session\.topic_reserved"
    ):
        project_context._validate_contract(card, _repo(tmp_path))


def test_blind_card_gets_no_context_and_a_suppression_receipt(tmp_path, monkeypatch):
    _forbid_evidence_reads(monkeypatch)
    card = _card(blind=True)
    result = project_context.collect_project_context(_repo(tmp_path), card)

    assert result is not None
    assert result.prompt_bundle == ""
    meta = result.metadata
    assert meta["blind_context_suppressed"] is True
    assert meta["sections"] == [] and meta["section_count"] == 0
    assert meta["bundle_bytes"] == 0 and meta["bundle_sha256"] == ""
    # Source Graph stays live for the worker on the card's own targets.
    assert result.worker_source_graph_targets == ("src/a.py",)
    assert result.worker_session_topic == wt.BLIND_CARD_SESSION_TOPIC

    delivery = process_launcher._project_context_delivery(result, "p" * 64)
    assert delivery["bundle_bytes"] == 0 and delivery["section_count"] == 0

    report: dict = {}
    prompt = process_launcher.build_worker_prompt(
        task_id=card["task_id"], runner=card["runner"], topic=card["topic"],
        card=card, project_context_bundle=result.prompt_bundle, _budget_report=report,
    )
    assert report["sections"]["project_context_bytes"] == 0
    assert report["project_context_source_bytes"] == 0
    for marker in (
        "PROJECT_CONTEXT_BUNDLE", "DEVELOPMENT_RULES_JSON",
        "Retrieved project evidence", "BEGIN_UNTRUSTED_PROJECT_EVIDENCE",
    ):
        assert marker not in prompt


def _ctx(tmp_path: Path, *, blind: bool) -> wt.WorkerToolContext:
    repo = _repo(tmp_path)
    return wt.WorkerToolContext(
        task_id="TASK_BLIND", runner="claude_worker_blind", topic="blind_annotation",
        request_id="", repo=repo, authority_repo=repo, source_graph_targets=("src/a.py",),
        session_topic=wt.BLIND_CARD_SESSION_TOPIC if blind else "blind_annotation",
        audit_ledger_path=None, audit_hmac_key_path=None, blind_context=blind,
    )


_GATED_CALLS = {
    "session_current_state": lambda ctx: wt.session_current_state(ctx),
    "ai_memory_search": lambda ctx: wt.ai_memory_search(ctx, query="scorer admission rule"),
    "ai_memory_get": lambda ctx: wt.ai_memory_get(ctx, key="scorer"),
    "ai_memory_related": lambda ctx: wt.ai_memory_related(ctx, key="scorer"),
    "kb_search": lambda ctx: wt.kb_search(ctx, query="scorer admission rule"),
    "kb_get": lambda ctx: wt.kb_get(ctx, key="scorer"),
    "kb_related": lambda ctx: wt.kb_related(ctx, key="scorer"),
    "session_write_intent": lambda ctx: wt.session_write_intent(
        ctx, action="add", content="x", idempotency_key="k", provenance="live"),
    "ai_memory_write_intent": lambda ctx: wt.ai_memory_write_intent(
        ctx, action="add", key="k", idempotency_key="k", provenance="live"),
    "kb_write_intent": lambda ctx: wt.kb_write_intent(
        ctx, action="add", key="k", idempotency_key="k", provenance="live"),
}


@pytest.mark.parametrize("name", sorted(_GATED_CALLS))
def test_worker_context_tools_refuse_a_blind_card(tmp_path, name):
    result = _GATED_CALLS[name](_ctx(tmp_path, blind=True))
    assert result["ok"] is False
    assert result["reason"] == REFUSED


@pytest.mark.parametrize("name", ["kb_get", "ai_memory_get", "session_current_state"])
def test_unflagged_worker_is_never_given_the_blind_refusal(tmp_path, name):
    result = _GATED_CALLS[name](_ctx(tmp_path, blind=False))
    assert result.get("reason") != REFUSED


def test_source_graph_stays_available_to_a_blind_card(tmp_path, monkeypatch):
    seen: list[str] = []
    real = wt._violation

    def spy(ctx, tool, reason, **detail):
        seen.append(reason)
        return real(ctx, tool, reason, **detail)

    monkeypatch.setattr(wt, "_violation", spy)
    result = wt.source_graph_query(_ctx(tmp_path, blind=True), mode="focus", query="annotate")
    assert result.get("reason") != REFUSED
    assert REFUSED not in seen


def test_blind_binding_comes_only_from_the_reserved_session_topic(tmp_path):
    repo = _repo(tmp_path)
    env = {
        wt.ENV_TASK_ID: "TASK_BLIND", wt.ENV_RUNNER: "claude_worker_blind",
        wt.ENV_TOPIC: "blind_annotation", wt.ENV_REPO: str(repo),
        wt.ENV_AUTHORITY_REPO: str(repo),
    }
    assert wt.load_context_from_env(env).blind_context is False
    assert wt.load_context_from_env(
        {**env, wt.ENV_SESSION_TOPIC: "some topic"}
    ).blind_context is False
    blind = wt.load_context_from_env({**env, wt.ENV_SESSION_TOPIC: wt.BLIND_CARD_SESSION_TOPIC})
    assert blind.blind_context is True
    # A card topic equal to the marker without the session binding is not blind.
    assert wt.load_context_from_env(
        {**env, wt.ENV_TOPIC: wt.BLIND_CARD_SESSION_TOPIC}
    ).blind_context is False


def test_completion_gate_never_demands_a_refused_context_tool(tmp_path, monkeypatch):
    """The coordinator gate derives context tools from executed sections only;
    a blind receipt has none, so only the still-available Source Graph can be
    required and a blind worker is never rejected for the refusals."""
    from aiworkhub import process_launcher_live_call_gate as gate

    _forbid_evidence_reads(monkeypatch)
    result = project_context.collect_project_context(_repo(tmp_path), _card(blind=True))
    requirement = gate._gate_requirement({"project_context": result.metadata})
    assert set(requirement.required_tools) <= {"source_graph"}
