"""NF-2026-02830: the manager rank excludes a route whose capability card is not loaded.

``route_eligibility`` used to treat a vscode_lm-family route whose card could
not be found as eligible, so the manager rank could pick an adapter for a card
it could not prove that adapter serves.  With ``require_capability_evidence``
such a route is excluded as ``capability:capability_unknown:<lookup>``; the
default keeps every other caller exactly as before.  Fixtures only.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, manager_ai_tools, task_store, workforce_catalog, workforce_router  # noqa: E402

_NOW = "2026-12-19T00:00:00+00:00"


def _row(worker_id: str, adapter_id: str, model: str, provider: str = "openai") -> dict:
    return {
        "worker_id": worker_id,
        "adapter_id": adapter_id,
        "effective_adapter_id": adapter_id,
        "adapter_fallback_used": False,
        "execution_runner": workforce_catalog.execution_runner(worker_id, adapter_id),
        "model": model,
        "provider": provider,
        "enabled": True,
        "available": True,
        "launch_eligible": True,
        "implementation_worker": True,
        "supports": ["code"],
        "tools": ["filesystem"],
        "max_context_tokens": 1_000_000,
        "max_risk": "critical",
        "quality_ceiling": 1.0,
        "manager_score_adjustment": 0.0,
        "outcomes": {"sample_count": 0},
        "cost_per_accepted_outcome": {},
    }


_MIXED = [
    _row("claude-sonnet-5", "claude_cli", "sonnet", provider="anthropic"),
    _row("copilot-gpt-5.5", "vscode_lm", "gpt-5.5"),
    _row("deepseek-v4-pro", "deepseek_vscode_lm", "deepseek-v4-pro", provider="deepseek"),
]
_UNKNOWN = "capability:capability_unknown:unknown_task_id"


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    return root


def _insert_card(root: Path, task_id: str, validation: list[str]) -> None:
    card = {
        "task_id": task_id,
        "runner": "claude_sonnet-4.6",
        "topic": "rank_capability_unknown",
        "objective": "rank with a loaded card",
        "status": "pending",
        "worker_status": "unclaimed",
        "claimed_by": None,
        "allowed_writes": ["out/result.json"],
        "risk_tier": "low",
        "validation": validation,
        "history": [],
    }
    conn = sqlite3.connect(task_store.storage_readiness(root).canonical_db)
    try:
        conn.execute(
            "INSERT INTO tasks "
            "(task_id,runner,topic,mode,status,worker_status,priority,objective,"
            "card_json,created_at,updated_at,claimed_by) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, "claude_sonnet-4.6", "rank_capability_unknown", "solo", "pending",
             "unclaimed", "normal", "rank with a loaded card",
             json.dumps(card, ensure_ascii=False, sort_keys=True), _NOW, _NOW, None),
        )
        conn.commit()
    finally:
        conn.close()


def _task(task_id: str) -> workforce_router.TaskRequirements:
    return workforce_router.TaskRequirements.build(
        task_id=task_id, repo_id="repo", kinds=["code"], risk="low", tool_needs=["filesystem"]
    )


def _order(decision: dict) -> list[tuple]:
    return [
        (c["worker_id"], c["adapter_id"], c["model"], c["excluded"], c.get("score"))
        for c in decision["candidates"]
    ]


def test_route_eligibility_names_card_unknown_for_a_vscode_lm_route() -> None:
    route = _MIXED[1]
    assert workforce_catalog.route_eligibility(route) == ""
    assert workforce_catalog.route_eligibility(route, card_unknown="unknown_task_id") == _UNKNOWN
    # A route outside the vscode_lm family never needed the capability card.
    assert workforce_catalog.route_eligibility(_MIXED[0], card_unknown="unknown_task_id") == ""
    # An unreadable card is a stronger fact than an unknown one.
    assert workforce_catalog.route_eligibility(
        route, card_unreadable="OSError", card_unknown="unknown_task_id"
    ) == "capability:card_unreadable:OSError"


def test_rank_with_evidence_required_excludes_a_route_with_no_loaded_card(repo) -> None:
    decision = workforce_catalog.rank_task(
        repo,
        _task("NF02830_UNKNOWN"),
        catalog={"workers": _MIXED},
        require_capability_evidence=True,
    )
    assert {c["adapter_id"] for c in decision["candidates"]} == {"claude_cli"}
    excluded = {r["worker_id"]: r["reason"] for r in decision["excluded_routes"]}
    assert excluded == {"copilot-gpt-5.5": _UNKNOWN, "deepseek-v4-pro": _UNKNOWN}
    assert decision["selected_worker_id"] == "claude-sonnet-5"
    assert decision["card_capability"]["card_lookup"] == "unknown_task_id"


def test_rank_without_the_flag_ranks_exactly_as_before(repo) -> None:
    decision = workforce_catalog.rank_task(repo, _task("NF02830_DEFAULT"), catalog={"workers": _MIXED})
    assert len(decision["candidates"]) == 3
    assert decision["excluded_routes"] == []
    explicit = workforce_catalog.rank_task(
        repo, _task("NF02830_DEFAULT"), catalog={"workers": _MIXED}, require_capability_evidence=False
    )
    assert explicit == decision


def test_a_loaded_card_ranks_identically_with_or_without_the_flag(repo) -> None:
    _insert_card(repo, "NF02830_LOADED", ["python -m pytest -q tests/test_x.py"])
    plain = workforce_catalog.rank_task(repo, _task("NF02830_LOADED"), catalog={"workers": _MIXED})
    strict = workforce_catalog.rank_task(
        repo, _task("NF02830_LOADED"), catalog={"workers": _MIXED}, require_capability_evidence=True
    )
    assert strict["card_capability"]["card_lookup"] == "loaded"
    assert strict["excluded_routes"] == []
    assert _order(strict) == _order(plain)
    assert len(strict["candidates"]) == 3


def test_manager_workforce_rank_requires_capability_evidence(monkeypatch, repo) -> None:
    monkeypatch.setattr(
        manager_ai_tools, "_invoke", lambda call: call(SimpleNamespace(authority_repo=repo))
    )
    monkeypatch.setattr(core, "repository_current", lambda: {"repo_id": "repo"})
    monkeypatch.setattr(
        workforce_catalog, "build_routing_catalog", lambda *a, **kw: {"workers": _MIXED}
    )
    decision = manager_ai_tools.workforce_rank(
        task_id="NF02830_MANAGER", kinds=["code"], risk="low", tool_needs=["filesystem"]
    )
    assert {c["adapter_id"] for c in decision["candidates"]} == {"claude_cli"}
    assert {r["reason"] for r in decision["excluded_routes"]} == {_UNKNOWN}
