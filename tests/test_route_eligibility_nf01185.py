"""NF-2026-01185: rank, reroute and the catalog share ONE route-eligibility rule.

Every route ``rank_task`` offers as available must be accepted by
``core.reroute_launch_identity`` under the same runner+adapter+model, and a card
whose validation needs a native toolchain or shell must never be offered a
vscode_lm-family route (launch refuses it with ``capability:<reason>``).
Catalog fixtures only: no live CLI, no network.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, task_store, workforce_catalog, workforce_router  # noqa: E402

_NOW = "2026-12-17T00:00:00+00:00"
_FROM_RUNNER = "claude_sonnet-4.6"
_MANAGER = "nf01185-manager"


def _row(
    worker_id: str,
    adapter_id: str,
    model: str,
    *,
    effective_adapter_id: str | None = None,
    provider: str = "openai",
    available: bool = True,
) -> dict:
    effective = effective_adapter_id or adapter_id
    return {
        "worker_id": worker_id,
        "adapter_id": adapter_id,
        "effective_adapter_id": effective,
        "adapter_fallback_used": effective != adapter_id,
        "execution_runner": workforce_catalog.execution_runner(worker_id, effective),
        "model": model,
        "provider": provider,
        "enabled": True,
        "available": available,
        "launch_eligible": available,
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


# codex_cli: a codex worker whose codex_cli route fell back to vscode_lm shares
# its runner with the editor-discovered projection of the same model.
_CODEX_CASE = [
    _row("gpt-5.3-codex", "codex_cli", "gpt-5.3-codex", effective_adapter_id="vscode_lm"),
    _row("gpt-5.3-codex", "vscode_lm", "gpt-5.3-codex"),
]
# duplicate-row: a plain and a proxy variant resolve to one opencode runner.
_DUPLICATE_CASE = [
    _row("grok-4.7", "opencode_cli", "xai/grok-4.7", provider="xai"),
    _row("opencode-grok-4.7", "opencode_cli", "opencode-go/grok-4.7", provider="opencode"),
]
# vscode_lm: an explicit copilot worker and the editor-discovered model row.
_VSCODE_CASE = [
    _row("copilot-gpt-5.5", "vscode_lm", "gpt-5.5"),
    _row("gpt-5.5", "vscode_lm", "gpt-5.5"),
]


@pytest.fixture
def repo(monkeypatch, tmp_path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    monkeypatch.setattr(core, "_verified_manager_actor", lambda: _MANAGER)
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *a, **kw: None)
    return root


def _insert_pristine(root: Path, task_id: str, validation: list[str] | None = None) -> None:
    card = {
        "task_id": task_id,
        "runner": _FROM_RUNNER,
        "topic": "terminal_retry",
        "objective": "reroute to a ranked route",
        "status": "pending",
        "worker_status": "unclaimed",
        "claimed_by": None,
        "allowed_writes": ["out/result.json"],
        "risk_tier": "low",
        "history": [],
    }
    if validation is not None:
        card["validation"] = validation
    conn = sqlite3.connect(task_store.storage_readiness(root).canonical_db)
    try:
        conn.execute(
            "INSERT INTO tasks "
            "(task_id,runner,topic,mode,status,worker_status,priority,objective,"
            "card_json,created_at,updated_at,claimed_by) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, _FROM_RUNNER, "terminal_retry", "solo", "pending", "unclaimed",
             "normal", "reroute to a ranked route",
             json.dumps(card, ensure_ascii=False, sort_keys=True), _NOW, _NOW, None),
        )
        conn.commit()
    finally:
        conn.close()


def _task(task_id: str) -> workforce_router.TaskRequirements:
    return workforce_router.TaskRequirements.build(
        task_id=task_id,
        repo_id="repo",
        kinds=["code"],
        risk="low",
        tool_needs=["filesystem"],
    )


def _available(decision: dict) -> list[dict]:
    return [item for item in decision["candidates"] if not item["excluded"]]


@pytest.mark.parametrize(
    "rows",
    [_CODEX_CASE, _DUPLICATE_CASE, _VSCODE_CASE],
    ids=["codex_cli", "duplicate_row", "vscode_lm"],
)
def test_every_ranked_available_route_is_accepted_by_reroute(monkeypatch, repo, rows):
    monkeypatch.setattr(workforce_catalog, "build_catalog", lambda *a, **kw: {"workers": rows})
    decision = workforce_catalog.rank_task(repo, _task("NF01185_RANK"), catalog={"workers": rows})
    offered = _available(decision)
    assert offered, decision
    identities = [
        (item["execution_runner"], item["adapter_id"]) for item in offered
    ]
    # One runner+adapter is one launch identity: rank never offers it twice.
    assert len(identities) == len(set(identities)), identities
    for index, item in enumerate(offered):
        task_id = f"NF01185_REROUTE_{index}"
        _insert_pristine(repo, task_id)
        result = core.reroute_launch_identity(
            task_id,
            from_runner=_FROM_RUNNER,
            to_runner=item["execution_runner"],
            to_adapter_id=item["adapter_id"],
            to_model=item["model"],
            reason="nf01185 ranked route",
        )
        assert result["ok"] is True, (item, result)
        assert result["to_runner"] == item["execution_runner"]


def test_duplicate_loser_is_listed_with_a_named_reason(repo):
    decision = workforce_catalog.rank_task(
        repo, _task("NF01185_DUP"), catalog={"workers": _DUPLICATE_CASE}
    )
    loser = next(
        item for item in decision["candidates"] if item["worker_id"] == "opencode-grok-4.7"
    )
    assert loser["excluded"] is True
    assert loser["availability_reason"] == "workforce_route_duplicate:winner=grok-4.7"
    assert decision["selected_worker_id"] == "grok-4.7"


def test_reroute_to_an_advertised_codex_cli_row_names_the_effective_route(monkeypatch, repo):
    rows = [_row("gpt-5.3-codex", "codex_cli", "gpt-5.3-codex", effective_adapter_id="vscode_lm")]
    monkeypatch.setattr(workforce_catalog, "build_catalog", lambda *a, **kw: {"workers": rows})
    _insert_pristine(repo, "NF01185_CODEX_ABSENT")
    result = core.reroute_launch_identity(
        "NF01185_CODEX_ABSENT",
        from_runner=_FROM_RUNNER,
        to_runner="codex_gpt-5.3-codex",
        to_adapter_id="codex_cli",
        to_model="gpt-5.3-codex",
        reason="nf01185 advertised adapter",
    )
    assert result["ok"] is False
    error = json.dumps(result)
    assert "workforce_route_absent" in error
    assert "advertised_route=runner=copilot_gpt-5.3-codex:adapter=vscode_lm" in error


_MIXED = [
    _row("claude-sonnet-5", "claude_cli", "sonnet", provider="anthropic"),
    _row("copilot-gpt-5.5", "vscode_lm", "gpt-5.5"),
    _row("deepseek-v4-pro", "deepseek_vscode_lm", "deepseek-v4-pro", provider="deepseek"),
]


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        ("cmake --build build", "capability:native_toolchain:cmake"),
        ("bash scripts/check.sh", "capability:shell:bash"),
    ],
)
def test_rank_drops_vscode_lm_routes_for_a_native_toolchain_card(repo, command, reason):
    _insert_pristine(repo, "NF01185_NATIVE", validation=[command])
    # An unavailable vscode-family row is dropped too: capability is judged
    # before readiness, exactly as launch does.
    workers = [*_MIXED, _row("glm-5.2", "glm_vscode_lm", "glm-5.2", provider="zhipu", available=False)]
    decision = workforce_catalog.rank_task(
        repo, _task("NF01185_NATIVE"), catalog={"workers": workers}
    )
    adapters = {item["adapter_id"] for item in decision["candidates"]}
    assert adapters == {"claude_cli"}, decision["candidates"]
    excluded = {item["worker_id"]: item["reason"] for item in decision["excluded_routes"]}
    assert excluded == {"copilot-gpt-5.5": reason, "deepseek-v4-pro": reason, "glm-5.2": reason}
    assert decision["selected_worker_id"] == "claude-sonnet-5"
    assert decision["card_capability"]["card_lookup"] == "loaded"


def test_rank_refuses_vscode_lm_routes_when_the_card_is_unreadable(monkeypatch, repo):
    def unreadable(*_args, **_kwargs):
        raise OSError("disk")

    monkeypatch.setattr(workforce_catalog.task_store, "get_task", unreadable)
    decision = workforce_catalog.rank_task(
        repo, _task("NF01185_UNREADABLE"), catalog={"workers": _MIXED}
    )
    assert {item["adapter_id"] for item in decision["candidates"]} == {"claude_cli"}
    assert {item["reason"] for item in decision["excluded_routes"]} == {
        "capability:card_unreadable:OSError"
    }


def test_rank_keeps_vscode_lm_routes_for_plain_pytest_validation(repo):
    _insert_pristine(
        repo, "NF01185_PYTEST", validation=["python -m pytest -q tests/test_x.py"]
    )
    decision = workforce_catalog.rank_task(
        repo, _task("NF01185_PYTEST"), catalog={"workers": _MIXED}
    )
    adapters = {item["adapter_id"] for item in decision["candidates"]}
    assert adapters == {"claude_cli", "vscode_lm", "deepseek_vscode_lm"}
    assert decision["excluded_routes"] == []


def test_rank_with_unknown_task_id_keeps_current_behaviour(repo):
    decision = workforce_catalog.rank_task(
        repo, _task("NF01185_UNKNOWN"), catalog={"workers": _MIXED}
    )
    assert len(decision["candidates"]) == 3
    assert decision["excluded_routes"] == []
    assert decision["card_capability"]["card_lookup"] == "unknown_task_id"


def test_reroute_refuses_a_vscode_lm_route_for_a_native_toolchain_card(monkeypatch, repo):
    rows = [_row("copilot-gpt-5.5", "vscode_lm", "gpt-5.5")]
    monkeypatch.setattr(workforce_catalog, "build_catalog", lambda *a, **kw: {"workers": rows})
    _insert_pristine(repo, "NF01185_REROUTE_NATIVE", validation=["cmake --build build"])
    result = core.reroute_launch_identity(
        "NF01185_REROUTE_NATIVE",
        from_runner=_FROM_RUNNER,
        to_runner="copilot_gpt-5.5",
        to_adapter_id="vscode_lm",
        to_model="gpt-5.5",
        reason="nf01185 native card",
    )
    assert result["ok"] is False
    assert "capability:native_toolchain:cmake" in json.dumps(result)


def test_rank_and_reroute_call_the_one_eligibility_rule(monkeypatch, repo):
    calls: list[str] = []
    original = workforce_catalog.route_eligibility

    def spy(route, **kwargs):
        calls.append(str(route.get("worker_id") or ""))
        return original(route, **kwargs)

    monkeypatch.setattr(workforce_catalog, "route_eligibility", spy)
    rows = [_row("copilot-gpt-5.5", "vscode_lm", "gpt-5.5")]
    monkeypatch.setattr(workforce_catalog, "build_catalog", lambda *a, **kw: {"workers": rows})
    workforce_catalog.rank_task(repo, _task("NF01185_SPY"), catalog={"workers": rows})
    assert "copilot-gpt-5.5" in calls
    calls.clear()
    _insert_pristine(repo, "NF01185_SPY_REROUTE")
    result = core.reroute_launch_identity(
        "NF01185_SPY_REROUTE",
        from_runner=_FROM_RUNNER,
        to_runner="copilot_gpt-5.5",
        to_adapter_id="vscode_lm",
        to_model="gpt-5.5",
        reason="nf01185 spy",
    )
    assert result["ok"] is True, result
    assert "copilot-gpt-5.5" in calls


def test_eligibility_rule_resolves_duplicates_and_fails_closed() -> None:
    rows = workforce_catalog.resolve_duplicate_routes(_VSCODE_CASE)
    verdicts = {row["worker_id"]: workforce_catalog.route_eligibility(row) for row in rows}
    assert verdicts == {
        "copilot-gpt-5.5": "",
        "gpt-5.5": "workforce_route_duplicate:winner=copilot-gpt-5.5",
    }
    disabled = dict(_VSCODE_CASE[0], enabled=False)
    assert workforce_catalog.route_eligibility(disabled) == "workforce_route_disabled"
    missing = {key: value for key, value in _VSCODE_CASE[0].items() if key != "available"}
    assert workforce_catalog.route_eligibility(missing) == "workforce_route_unavailable"


def test_codex_fallback_loser_does_not_overwrite_the_winner_annotation(repo):
    decision = workforce_catalog.rank_task(
        repo, _task("NF01185_CODEX_KEY"), catalog={"workers": list(reversed(_CODEX_CASE))}
    )
    keys = [(c["worker_id"], c["adapter_id"], c["model"]) for c in decision["candidates"]]
    assert len(keys) == len(set(keys)), keys
    winner = next(c for c in decision["candidates"] if not c["excluded"])
    assert winner["availability_reason"] == ""
    assert [r["reason"] for r in decision["excluded_routes"]] == [
        "workforce_route_duplicate:winner=gpt-5.3-codex"
    ]


def test_enabling_a_policy_disabled_route_through_upsert_makes_reroute_succeed(monkeypatch, repo):
    """NF-2026-02908: the reported symptom, over the real catalog and policy file."""
    model = "gpt-5.5-nf02908"
    worker = {
        "worker_id": "copilot-nf02908",
        "adapter_id": "vscode_lm",
        "model": model,
        "provider": "openai",
        "supports": ["code"],
        "tools": ["filesystem"],
        "max_context_tokens": 1_000_000,
        "max_risk": "critical",
        "implementation_worker": True,
    }
    preflight = {
        "providers": [{"adapter_id": "vscode_lm", "launchable": True, "observed_models": [model]}]
    }
    build = workforce_catalog.build_catalog
    monkeypatch.setattr(
        workforce_catalog,
        "build_catalog",
        lambda root, **kw: build(
            root, preflight=preflight, cards=[], process_rows=[], usage_rows=[]
        ),
    )
    _insert_pristine(repo, "NF02908_REROUTE")

    def upsert(enabled: bool) -> dict:
        return workforce_catalog.upsert_worker(
            repo,
            {**worker, "policy_enabled": enabled},
            actor={"role": "manager", "actor_id": _MANAGER},
        )

    def reroute() -> dict:
        return core.reroute_launch_identity(
            "NF02908_REROUTE",
            from_runner=_FROM_RUNNER,
            to_runner=workforce_catalog.execution_runner(worker["worker_id"], "vscode_lm"),
            to_adapter_id="vscode_lm",
            to_model=model,
            reason="nf02908 policy toggle",
        )

    assert upsert(False)["blocked_by"] == "repository_model_policy"
    refused = reroute()
    assert refused["ok"] is False
    assert "workforce_route_" in json.dumps(refused)

    assert upsert(True)["launchable"] is True
    accepted = reroute()
    assert accepted["ok"] is True, accepted
